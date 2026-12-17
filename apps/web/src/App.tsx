import { Routes, Route, HashRouter } from 'react-router-dom'
import SideNav from './components/SideNav'
import MarketPage from './pages/MarketPage'
import StrategiesPage from './pages/StrategiesPage'
import StrategyDetail from './pages/StrategyDetail'
import SignalDetail from './pages/SignalDetail'
import KnowledgePage from './pages/KnowledgePage'
import PortfolioDiagnosisPage from './pages/PortfolioDiagnosisPage'

const diagnosisOnly = import.meta.env.VITE_DIAGNOSIS_ONLY !== 'false'

export default function App() {
  return (
    <HashRouter>
      <div className="flex">
        <SideNav diagnosisOnly={diagnosisOnly} />
        <main className="flex min-h-screen min-w-0 flex-1 flex-col" style={{ marginLeft: 56 }}>
          <Routes>
            <Route path="/portfolio-diagnosis" element={<PortfolioDiagnosisPage />} />
            {!diagnosisOnly && <>
              <Route path="/" element={<MarketPage />} />
              <Route path="/market" element={<MarketPage />} />
              <Route path="/strategies" element={<StrategiesPage />} />
              <Route path="/knowledge" element={<KnowledgePage />} />
              <Route path="/strategies/:id" element={<StrategyDetail />} />
              <Route path="/signals/:id" element={<SignalDetail />} />
            </>}
            <Route path="*" element={<PortfolioDiagnosisPage />} />
          </Routes>
          <footer className="mt-auto border-t px-6 py-5 text-center text-xs text-gray-500">
            内测期间仅供研究参考。历史表现不代表未来收益，诊断与调仓推演不构成投资建议。投资有风险，决策需谨慎。
          </footer>
        </main>
      </div>
    </HashRouter>
  )
}
