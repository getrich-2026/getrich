import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { subscribeIdentityChange } from './api/auth'
import './index.css'
import App from './App.tsx'

const queryClient = new QueryClient()

const unsubscribe = subscribeIdentityChange((snapshot) => {
  for (const key of ['diagnosis-report', 'diagnosis-symbol-search']) {
    void queryClient.cancelQueries({ queryKey: [key] })
    queryClient.removeQueries({ queryKey: [key] })
  }
  if (snapshot.identityState === 'known') {
    void queryClient.invalidateQueries({ queryKey: ['diagnosis-session'] })
  }
})
if (import.meta.hot) import.meta.hot.dispose(unsubscribe)

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      <App />
    </QueryClientProvider>
  </StrictMode>,
)
