import { defineConfig } from 'vitest/config'
import path from 'path'

/** 单测配置：只跑 renderer 源码旁的 .test.ts，不引入 jsdom（用 stubGlobal 模拟 window/fetch）。 */
export default defineConfig({
  resolve: {
    alias: {
      '@': path.resolve(__dirname, './src/renderer/src'),
    },
  },
  test: {
    environment: 'node',
    include: ['src/**/*.test.ts'],
  },
})
