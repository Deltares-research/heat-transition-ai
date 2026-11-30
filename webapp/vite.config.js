import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

// https://vite.dev/config/
export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      '/ask': 'http://localhost:8000',
      '/health': 'http://localhost:8000',
      // Conversation memory: DELETE /sessions/<id> behind the "New chat"
      // button. Without it the request falls through to Vite, which answers
      // index.html and leaves the server still remembering the thread.
      '/sessions': 'http://localhost:8000',
    },
  },
})
