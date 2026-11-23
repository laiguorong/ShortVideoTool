/**
 * 「定位文件」共享逻辑：向后端取 abs-path → 存在则在文件管理器中选中，否则提示。
 *
 * 创作中心成品 / 发布记录 / 素材页三处按钮统一走这里。
 * 历史 bug：三处各自用裸 request() 却直接读 r.exists，而 exists 实际在
 * ApiResp.data 里，导致 exists 恒为 undefined，文件明明存在也永远提示不存在。
 * 现由 requestData() 统一拆信封，本函数统一处理存在性判断与提示。
 */
import { toast } from '@/components/ui/toast'
import { requestData } from './client'

export async function revealFile(apiPath: string, missingMessage = '文件不存在'): Promise<void> {
  try {
    if (!window.electronAPI) {
      toast('仅桌面端支持定位文件', 'error')
      return
    }
    const r = await requestData<{ abs_path: string; exists: boolean }>(apiPath)
    if (r.exists) await window.electronAPI.openPath(r.abs_path)
    else toast(missingMessage, 'error')
  } catch (e) {
    toast((e as Error).message, 'error')
  }
}
