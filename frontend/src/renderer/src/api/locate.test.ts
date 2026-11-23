import { beforeEach, describe, expect, it, vi } from 'vitest'
import { toast } from '@/components/ui/toast'
import { requestData } from './client'
import { revealFile } from './locate'

// 只 mock 依赖边界（UI 提示 / 文件系统 / 网络），被测的 requestData 与 revealFile 都是生产代码本身。
vi.mock('@/components/ui/toast', () => ({ toast: vi.fn() }))

const openPath = vi.fn()
const getBackendPort = vi.fn(async () => 8765)

function stubFetch(payload: unknown) {
  vi.stubGlobal('fetch', vi.fn(async () => ({
    ok: true,
    status: 200,
    json: async () => payload,
  })))
}

beforeEach(() => {
  vi.clearAllMocks()
  vi.stubGlobal('window', { electronAPI: { getBackendPort, openPath } })
})

describe('requestData —— 拆 ApiResp 信封', () => {
  it('返回 data 层对象，不是整个信封（历史 bug：直接读信封上的 exists 恒为 undefined）', async () => {
    const data = { abs_path: 'H:\\ShortVideoToolData\\finished\\x.mp4', exists: true }
    stubFetch({ code: 0, message: 'ok', data })

    const result = await requestData<typeof data>('/x/abs-path')

    expect(result).toEqual(data)
    expect(result.exists).toBe(true)
    expect(fetch).toHaveBeenCalledWith('http://127.0.0.1:8765/api/x/abs-path', expect.anything())
  })

  it('data 为 null 时抛明确错误，不把 null 交给调用方', async () => {
    stubFetch({ code: 500, message: 'boom', data: null })

    await expect(requestData('/x/abs-path')).rejects.toThrow('接口未返回数据')
  })
})

describe('revealFile —— 创作中心 / 发布记录 / 素材页共用的定位逻辑', () => {
  it('文件存在：用后端返回的 abs_path 打开并选中，不弹提示', async () => {
    const absPath = 'H:\\ShortVideoToolData\\finished\\x.mp4'
    stubFetch({ code: 0, message: 'ok', data: { abs_path: absPath, exists: true } })

    await revealFile('/creation/videos/1/abs-path')

    expect(openPath).toHaveBeenCalledTimes(1)
    expect(openPath).toHaveBeenCalledWith(absPath)
    expect(toast).not.toHaveBeenCalled()
  })

  it('文件不存在：用自定义文案提示，且不打开', async () => {
    stubFetch({ code: 0, message: 'ok', data: { abs_path: '...', exists: false } })

    await revealFile('/publish/records/1/abs-path', '成品文件不存在')

    expect(openPath).not.toHaveBeenCalled()
    expect(toast).toHaveBeenCalledWith('成品文件不存在', 'error')
  })

  it('文件不存在（默认文案）：素材页与创作中心走同一提示', async () => {
    stubFetch({ code: 0, message: 'ok', data: { abs_path: '...', exists: false } })

    await revealFile('/materials/1/abs-path')

    expect(toast).toHaveBeenCalledWith('文件不存在', 'error')
  })

  it('非桌面端：先提示，不发请求', async () => {
    vi.stubGlobal('window', {})

    await revealFile('/x/abs-path')

    expect(toast).toHaveBeenCalledWith('仅桌面端支持定位文件', 'error')
    expect(fetch).not.toHaveBeenCalled()
  })

  it('网络异常：提示后端无响应，不吞错、不误报文件不存在', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => { throw new Error('ECONNREFUSED') }))

    await revealFile('/x/abs-path')

    expect(openPath).not.toHaveBeenCalled()
    expect(toast).toHaveBeenCalledWith('后端无响应，请检查服务是否启动', 'error')
  })
})
