# 嵌套 Cube 外层共享挂载阻塞

日期：2026-10-15
Owner：docker/cube/run-vm.sh
关联决策：[共享挂载恢复与压力验证](../decisions/implemented/2026-10-15-sandbox-environment.md)

## 影响

开发嵌套 Linux/KVM 节点的共享文件请求持续阻塞，环境恢复页面报 ReadTimeout，真实沙盒集成与 Agent 执行链路均失败。节点保留两个原用户环境，恢复未替换实例、未清除 Home，共享文件回读无丢失；此前其他节点是否受影响未知。

## 事实时间线

时间均为 Asia/Shanghai，来源为容器、Guest 内核日志与维护记录。10 月 14 日 20:28:25 已有同类共享目录 bind mount 超过 3 秒，mount 与 ls 阻塞超过 122 秒并进入 FUSE 元数据等待；23:29 API 与 worker 重载；23:30:43 本轮 bind mount 再超时并返回 `CreateStorageFailed`；23:37 worker 维护环境出现 ReadTimeout，virtiofsd 与 Cube 控制面存活。10 月 15 日 00:46 起确认无活动任务和命令后备份证据、停服务并同步根文件系统，Guest 未完成关停，节点容器等 120 秒后以 137 退出；00:56 磁盘备份 `qemu-img check` 无错误；01:00 起原盘重启，原实例命令、Home、休眠与恢复通过，2547 个共享文件与链接一致，随后执行 integration、Agent E2E、重复 fuzz 与旧队列隔离对照。

## 因果链

### 共享通道与阻塞位置

外层 virtiofsd 经 QEMU 把宿主目录导出为节点的 `/data/shared/yuxi`，Cubelet 再把用户子目录绑定到内层用户 VM。两次故障的内核栈都停在外层路径解析：`readlink → filename_lookup → fuse_dentry_revalidate` 或 `inode_permission → fuse_permission → fuse_do_getattr`，最终落在 `fuse_simple_request → request_wait_answer`。栈定位的是 LOOKUP/GETATTR 元数据通道，没有写入或 fsync 阻塞的记录。

### 进程存活和 SIGKILL 都不能恢复

外层 FUSE 元数据请求一直在等，Cubelet 的挂载无法完成，用户环境恢复和命令执行也被挡住。Cubelet 的 mount 子进程即使在超时后收到 SIGKILL，内核等待仍会持续。本轮关机时 Cubelet 两次被强制结束都没有退出，共享目录卸载报 busy，随后文件系统同步超时。导出进程和控制服务存活，只能证明进程在线。

### 候选条件与未证明的触发

20:28 的同类故障早于 23:29 的 API/worker 重载，所以后者不是本次排查发现的首次故障时点；具体触发条件仍需独立证明。默认 128 队列也只是候选相关条件。按上游示例设置为 1024 并恢复节点后，业务通道正常；旧 128 队列的隔离短时压力没有复现。

### 上游缺陷与当前版本

2026 年 10 月 15 日回读执行节点：外层 QEMU `1:8.2.2+ds-0ubuntu1.18`、virtiofsd `1.10.0-1ubuntu0.1`（Ubuntu 24.04），Guest 内核 `6.6.119-49.21.oc9.x86_64`；外层由开发节点镜像提供，与 Cube 内层用户 VM 进程分别管理。[QEMU 修复 1ba9a522](https://github.com/qemu/qemu/commit/1ba9a5220325dd5260a0c37b6299ce38364a5120)处理通知 eventfd 切换竞态：旧实现发出 `SET_VRING_CALL` 后立即继续，后端可能仍写入旧的 masked eventfd；修复用 `NEED_REPLY` 与 `REPLY_ACK` 等待后端确认。Guest 未收到通知时，EVENT_IDX 还可能抑制后续完成通知，形成持续等待。

Ubuntu 该版本的源码与[发行补丁包](https://archive.ubuntu.com/ubuntu/pool/main/q/qemu/qemu_8.2.2+ds-0ubuntu1.18.debian.tar.xz)均无此修复，官方 QEMU `v10.2.0` 已有。virtiofsd 的 watchdog 提案 !272 因 QEMU 问题已修复而关闭且未合入，升级 virtiofsd 不等于修复此竞态。该缺陷是当前优先验证的根因假设：历史现场没有 virtqueue 索引、eventfd 切换记录和 virtiofsd 线程栈，无法证明当时命中这一竞态；journal 无 OOM、FD 耗尽或 ENOSPC 记录，也不足以排除无日志的资源问题。

## 安全网为何漏过

原 unit 与健康检查只覆盖协议、配置和进程存活，观察不到 Guest 内核的长期 FUSE 等待；既有真实 integration 只覆盖单场景用户语义，缺少批量共享 I/O 与休眠后先读旧值的组合压力。

## 修正与验证

恢复保留节点磁盘和原环境引用，显式队列配置由 run-vm.sh 拥有；恢复及压力结束后重读数据库身份与宿主共享字节，原环境健康且空闲，共享文件一致，故障前离线磁盘与私有文件归档保留。共享挂载 fuzz 与配置 guard 已加入回归，guard 只约束配置，不是历史阻塞的 reproducer；离线旧队列副本的 1024 次 1 MiB 写入、6 个测试 VM 生命周期和 80000 次 stat 全部通过，作为未复现的反证保留。实际命令、结果与未验证范围见[关联决策的验证部分](../decisions/implemented/2026-10-15-sandbox-environment.md#验证)。

### 通知丢失的隔离验证

后续调查在离线备份链的只读挂载加新 qcow2 overlay 上建了独立、无外网连接的测试节点，禁用 Cubelet 和 Docker，导出全新 tmpfs 目录，不访问在线用户共享目录；虚拟机、内核及共享程序版本与现场一致，未做生产性能比较。实验只吞掉 `SET_VRING_CALL` 传递的 eventfd 上一次完成通知的 write，不暂停 virtiofsd；源码顺序是先 `add_used` 再发通知，实验未直接读取 used-ring 索引。队列 128 和 1024 各重复三次，都出现 `mount → readlink → fuse_permission → fuse_do_getattr → request_wait_answer`，静默观察至少三秒未完成；向同一 eventfd 重发通知后 0.105～0.122 秒内挂载成功，测试文件 15 字节，该时间含轮询与 SSH 回读。两种队列各补一次 SIGKILL：挂载进程由 S 状态转为 D 状态，仍停在相同的 FUSE 等待，重发通知后退出。

1024 队列另做无注入的 1/2/4/8 并发对照，120 轮 bind、只读 remount、unmount 和 12000 对 stat/realpath 均未自然复现。单次通知丢失足以产生现场的等待和不可立即终止的现象，扩大队列消除不了这个机制；它未复现 QEMU 的具体 eventfd 切换竞态，无法验证修复后的 QEMU 是否消除该竞态，直接吞通知在已修复的 QEMU 上仍可能制造等待，不能当作该补丁的通过判据。测试节点已停止并删除，在线节点和现有用户实例没有重启、重建或销毁；私有诊断目录保留注入源码、启动脚本和两种队列的 JSON 报告供复核，运行产物与用户备份不入库。准确的切换竞态实验和修复版本对照尚未完成。

## 防复发措施

启动配置 Owner 固定上游示例的显式队列，宿主配置 unit 拒绝无意恢复旧启动方式；这只保留上游配置，不构成根因修复，隔离实验里 128 和 1024 队列丢失一次完成通知后同样阻塞。[system-tests workflow](https://github.com/xerrors/Yuxi/blob/main/.github/workflows/system-tests.yml) 执行整个 sandbox integration 子树，共享 I/O 超时、旧值丢失、输出或退出码不符、持久句柄未清理时真实节点测试失败。[沙盒运维参考](../../advanced/sandbox-operations.md#运维与验证) 要求阻塞恢复先备份并保留原身份，再以文件、命令及休眠恢复结果验收，进程健康单独不足以声明恢复。

## 未解决风险

目前缺少不经人工吞通知就能稳定恢复历史故障的 reproducer；短时本机压力也不能证明长期不会再次阻塞。通知丢失机制的隔离注入已验证，具体 QEMU 竞态、修复版本对照、远程专用 runner、原生节点重启恢复和数小时 soak 仍未验证。没有新增自动重启或重建机制，避免在根因未闭合时改变用户环境及数据。

## 接手调查与修复验证

① 回读实际外层 QEMU 包版本与 `vhost_set_vring_file` 实现，确认选用的发行包确实包含 `1ba9a522` 或等价修复；版本号较新或升级 virtiofsd 都不构成证据。② 在隔离副本复现准确竞态：延迟后端安装 `SET_VRING_CALL` 的新 eventfd，同时改变 Guest 的 MSI-X/IRQ affinity 并发出元数据请求，记录旧/新 fd、通知与 ACK 的顺序，对照旧实现与含修复实现是否等待后端确认，禁止用无条件吞通知要求修复版自动恢复。③ 准确对照后，在隔离拓扑验证原实例重连、Home 和共享文件回读、命令、休眠恢复及取消清理，先读旧值再写入新值，避免覆写掩盖丢失。④ 部署外层 QEMU 修复需重启执行节点：选空闲窗口，保存原环境引用、文件校验和离线磁盘备份，恢复后核对原身份与代次；保持既有用户 VM 和数据，不以 rebuild、清库或自动重试代替修复。

原始证据入口是 Guest 历史 journal（20:28 与 23:30 两次故障启动）及 `/data/log/Cubelet/Cubelet-req.log`、`Cubelet-stat.log`。请求日志含环境与请求内容，只提取时间、错误类型和必要内核栈，不输出用户数据或凭据；私有离线备份含这些日志，禁止直接启动或写入备份盘。
