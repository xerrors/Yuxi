"""用户环境生命周期的持久锁键。"""


def user_environment_lock_key(uid: str) -> str:
    """用户环境生命周期与执行领取共同使用的锁键。"""
    return f"user-environment:{uid}"


def browser_wake_lock_key(uid: str) -> str:
    """aBridge session_open 唤醒专用锁，独立于 VM 生命周期锁。"""
    return f"browser-wake:{uid}"
