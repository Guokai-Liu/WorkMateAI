import {defineConfig} from 'vitest/config'
import react from '@vitejs/plugin-react'
export default defineConfig({
  plugins:[react()],
  server:{host:'127.0.0.1',port:5173, strictPort:true,cors:false,
    proxy:{'/api': {target:process.env.WM_PROXY || 'http://127.0.0.1:8000'}}},
  test:{environment:'jsdom',include:['src/**/*.test.{ts,tsx}']}
})
