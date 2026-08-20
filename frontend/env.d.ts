/// <reference types="vite/client" />

interface ModelFactoryNativeApi {
  /** 选择中文小说或数据文件，取消时返回空数组。 */
  select_source_files(): Promise<string[]>
  /** Select TXT/Markdown novels reserved for the one-time MF-0 model comparison. */
  select_model_selection_files(): Promise<string[]>
  /** Select one existing SSH private key; the app never copies it into its workspace. */
  select_ssh_identity_file(): Promise<string | null>
  /** Select the local llama.cpp CLI executable used by the independent GGUF smoke gate. */
  select_llama_cli_executable(): Promise<string | null>
}

interface Window {
  pywebview?: {
    api?: ModelFactoryNativeApi
  }
  __modelFactoryFlushBeforeClose?: () => Promise<boolean>
}

declare module '*.vue' {
  import type { DefineComponent } from 'vue'
  const component: DefineComponent<Record<string, unknown>, Record<string, unknown>, unknown>
  export default component
}
