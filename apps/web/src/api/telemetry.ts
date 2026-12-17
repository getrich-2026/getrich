import { diagnosisMock, ensureSession } from './auth'
import { http } from './client'
import { generateIdempotencyKey } from './diagnosis'

const sent = new Set<string>()

export async function trackDiagnosis(event: 'diagnosis.entry_viewed' | 'diagnosis.input_started') {
  if (diagnosisMock || sent.has(event)) return
  sent.add(event)
  try {
    const key = 'diagnosis.session_id'
    const session = sessionStorage.getItem(key) || generateIdempotencyKey()
    sessionStorage.setItem(key, session)
    const flag = `${session}:${event}`
    if (sessionStorage.getItem(flag)) return
    await ensureSession()
    await http.post('/telemetry/events', { events: [{ event_name: event, session_id: session }] })
    sessionStorage.setItem(flag, '1')
  } catch {
    console.warn('Diagnosis telemetry unavailable')
  }
}
