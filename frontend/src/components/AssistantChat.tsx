import { type FormEvent, useEffect, useRef, useState } from 'react'
import { Send, Sparkles, X } from 'lucide-react'
import { errorMessage } from '../api/client'
import { useApi } from '../api/ApiProvider'
import type { AssistantTurn } from '../api/types'

const MAX_QUESTION = 600
// The server uses the last few turns to follow up on a question.
const HISTORY_SENT = 6

const SUGGESTIONS = ['¿Cuánto gasté este mes?', '¿En qué categoría gasto más?', '¿Cuánto tengo disponible?']

interface Message extends AssistantTurn {
  id: number
  failed?: boolean
}

/** A floating button that opens a chat with the assistant. Answers are shown as plain text, never as markup. */
export function AssistantChat() {
  const api = useApi()
  const [open, setOpen] = useState(false)
  const [messages, setMessages] = useState<Message[]>([])
  const [text, setText] = useState('')
  const [waiting, setWaiting] = useState(false)
  const nextId = useRef(1)
  const endRef = useRef<HTMLDivElement>(null)
  const inputRef = useRef<HTMLInputElement>(null)

  useEffect(() => {
    if (open) inputRef.current?.focus()
  }, [open])

  useEffect(() => {
    endRef.current?.scrollIntoView?.({ block: 'end' })
  }, [messages, waiting, open])

  useEffect(() => {
    if (!open) return
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setOpen(false)
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [open])

  async function ask(question: string) {
    const clean = question.trim()
    if (!clean || waiting) return
    const history = messages.filter((m) => !m.failed).slice(-HISTORY_SENT).map(({ role, content }) => ({ role, content }))
    setMessages((current) => [...current, { id: nextId.current++, role: 'user', content: clean }])
    setText('')
    setWaiting(true)
    try {
      const result = await api.askAssistant(clean, history)
      setMessages((current) => [...current, { id: nextId.current++, role: 'assistant', content: result.answer }])
    } catch (error) {
      setMessages((current) => [
        ...current,
        { id: nextId.current++, role: 'assistant', content: errorMessage(error), failed: true },
      ])
    } finally {
      setWaiting(false)
    }
  }

  function submit(event: FormEvent) {
    event.preventDefault()
    void ask(text)
  }

  return (
    <>
      {open ? null : (
        <button
          type="button"
          aria-label="Abrir el asistente"
          onClick={() => setOpen(true)}
          className="glass fixed right-4 bottom-[calc(7.5rem+env(safe-area-inset-bottom))] z-30 flex size-12 items-center justify-center rounded-full text-emerald-400 active:brightness-90"
        >
          <Sparkles aria-hidden="true" size={22} />
        </button>
      )}
      {open ? (
        <div role="dialog" aria-label="Asistente" aria-modal="true" className="fixed inset-0 z-50 flex flex-col justify-end">
          <button type="button" aria-label="Cerrar el asistente" onClick={() => setOpen(false)} className="flex-1 bg-black/50" />
          <div className="mx-auto flex h-[78dvh] w-full max-w-xl flex-col rounded-t-3xl bg-slate-900 pb-[max(0.75rem,env(safe-area-inset-bottom))]">
            <header className="flex items-center justify-between px-4 pt-3 pb-2">
              <h2 className="text-lg font-semibold">Asistente</h2>
              <button
                type="button"
                aria-label="Cerrar"
                onClick={() => setOpen(false)}
                className="flex size-11 items-center justify-center rounded-xl active:bg-slate-800"
              >
                <X aria-hidden="true" size={22} />
              </button>
            </header>
            <div className="flex flex-1 flex-col gap-3 overflow-y-auto px-4 pb-2" aria-live="polite">
              {messages.length === 0 ? (
                <div className="flex flex-col gap-2 pt-2">
                  <p className="text-sm text-slate-400">
                    Pregúntame sobre tus cuentas, gastos, ingresos, presupuestos o cripto. Solo leo tus datos y el
                    modelo corre en tu servidor.
                  </p>
                  {SUGGESTIONS.map((suggestion) => (
                    <button
                      key={suggestion}
                      type="button"
                      onClick={() => void ask(suggestion)}
                      className="rounded-2xl bg-slate-800 px-4 py-3 text-left text-sm active:brightness-90"
                    >
                      {suggestion}
                    </button>
                  ))}
                </div>
              ) : null}
              {messages.map((message) => (
                <div
                  key={message.id}
                  className={
                    message.role === 'user'
                      ? 'ml-10 self-end rounded-2xl bg-emerald-600 px-4 py-2.5 text-sm whitespace-pre-wrap text-white'
                      : `mr-10 self-start rounded-2xl bg-slate-800 px-4 py-2.5 text-sm whitespace-pre-wrap ${message.failed ? 'text-rose-400' : ''}`
                  }
                >
                  {message.content}
                </div>
              ))}
              {waiting ? (
                <div role="status" className="mr-10 self-start rounded-2xl bg-slate-800 px-4 py-2.5 text-sm text-slate-400">
                  Pensando…
                </div>
              ) : null}
              <div ref={endRef} />
            </div>
            <form onSubmit={submit} className="flex items-center gap-2 px-4 pt-2">
              <input
                ref={inputRef}
                value={text}
                onChange={(event) => setText(event.target.value)}
                maxLength={MAX_QUESTION}
                placeholder="Escribe tu pregunta"
                aria-label="Pregunta"
                autoComplete="off"
                enterKeyHint="send"
                className="h-12 min-w-0 flex-1 rounded-2xl bg-slate-800 px-4 text-base outline-none placeholder:text-slate-500"
              />
              <button
                type="submit"
                aria-label="Enviar"
                disabled={waiting || !text.trim()}
                className="flex size-12 shrink-0 items-center justify-center rounded-full bg-emerald-500 text-slate-950 disabled:opacity-40"
              >
                <Send aria-hidden="true" size={20} />
              </button>
            </form>
          </div>
        </div>
      ) : null}
    </>
  )
}
