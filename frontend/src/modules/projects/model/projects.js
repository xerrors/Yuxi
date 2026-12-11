import { ref, watch } from 'vue'
import { defineStore } from 'pinia'
import { projectApi } from '@/apis/project_api'
import { useUserStore } from '@/modules/identity'

export const useProjectsStore = defineStore('projects', () => {
  const user = useUserStore()
  const projects = ref([])
  const isLoading = ref(false)
  const hasLoaded = ref(false)
  const error = ref('')
  let requestVersion = 0

  const invalidatePendingLoad = () => {
    requestVersion += 1
    isLoading.value = false
    error.value = ''
  }

  const loadProjects = async () => {
    const currentVersion = ++requestVersion
    isLoading.value = true
    error.value = ''
    try {
      const loadedProjects = (await projectApi.getProjects()) || []
      if (currentVersion === requestVersion) {
        projects.value = loadedProjects
        hasLoaded.value = true
      }
      return projects.value
    } catch (loadError) {
      if (currentVersion === requestVersion) error.value = '项目加载失败'
      throw loadError
    } finally {
      if (currentVersion === requestVersion) isLoading.value = false
    }
  }

  /** 清空会话项目，并阻止退出前的请求写回。 */
  const reset = () => {
    invalidatePendingLoad()
    projects.value = []
    hasLoaded.value = false
  }

  watch(() => user.sessionRevision, reset, { flush: 'sync' })

  const upsertProject = (project) => {
    if (!project?.id) return
    invalidatePendingLoad()
    projects.value = [project, ...projects.value.filter((item) => item.id !== project.id)]
  }

  const replaceProject = (project) => {
    if (!project?.id) return
    invalidatePendingLoad()
    projects.value = projects.value.map((item) => (item.id === project.id ? project : item))
  }

  const removeProject = (projectId) => {
    if (!projectId) return
    invalidatePendingLoad()
    projects.value = projects.value.filter((project) => project.id !== projectId)
  }

  return {
    projects,
    isLoading,
    hasLoaded,
    error,
    loadProjects,
    reset,
    upsertProject,
    replaceProject,
    removeProject
  }
})
