import { type FormEvent, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { Send, Sparkles, X } from 'lucide-react'
import { errorMessage } from '../api/client'
import { useApi } from '../api/ApiProvider'
import type { AssistantTurn } from '../api/types'
import { followKeyboard, lockPage } from '../lib/viewport'

const MAX_QUESTION = 600
// The server uses the last few turns to follow up on a question.
const HISTORY_SENT = 6
// A figure takes some seconds and an opinion about half a minute: after this, the wait is explained.
const LONG_WAIT_MS = 8000

const SUGGESTIONS = [
  '¿Qué opinas de mis finanzas este mes?',
  '¿En qué podría recortar?',
  '¿Qué cambió frente al mes pasado?',
  '¿Cuánto tengo disponible?',
]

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
  const [longWait, setLongWait] = useState(false)
  const nextId = useRef(1)
  const dialogRef = useRef<HTMLDivElement>(null)
  const titleRef = useRef<HTMLHeadingElement>(null)
  const listRef = useRef<HTMLDivElement>(null)
  const inputRef = useRef<HTMLInputElement>(null)

  const empty = messages.length === 0

  useLayoutEffect(() => {
    const dialog = dialogRef.current
    const list = listRef.current
    if (!open || !dialog || !list) return
    const unlock = lockPage(dialog, list)
    const unfollow = followKeyboard(dialog, list)
    return () => {
      unfollow()
      unlock()
    }
  }, [open])

  useEffect(() => {
    if (!open) return
    // On a touch screen, focus on the input would raise the keyboard over the suggestions.
    const touch = window.matchMedia?.('(pointer: coarse)').matches
    const target = touch ? titleRef.current : inputRef.current
    target?.focus({ preventScroll: true })
  }, [open])

  // Not `scrollIntoView`: on iOS it also moves the page.
  useLayoutEffect(() => {
    const list = listRef.current
    if (list && !empty) list.scrollTop = list.scrollHeight
  }, [messages, waiting, longWait, open, empty])

  useEffect(() => {
    if (!waiting) return
    const timer = setTimeout(() => setLongWait(true), LONG_WAIT_MS)
    return () => {
      clearTimeout(timer)
      setLongWait(false)
    }
  }, [waiting])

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
        <div
          ref={dialogRef}
          role="dialog"
          aria-label="Asistente"
          aria-modal="true"
          className="fixed inset-0 z-50 flex flex-col justify-end pt-[var(--hidden-top,0px)]"
        >
          <button type="button" aria-label="Cerrar el asistente" onClick={() => setOpen(false)} className="absolute inset-0 bg-black/50" />
          {/* It reaches under the keyboard, which is translucent, and its padding keeps the content above. */}
          <div className="relative mx-auto flex h-[calc(78dvh+var(--hidden-bottom,0px))] max-h-[calc(100%-env(safe-area-inset-top))] w-full max-w-xl flex-col rounded-t-3xl bg-slate-900 pb-[calc(var(--hidden-bottom,0px)+var(--sheet-gap,max(0.75rem,env(safe-area-inset-bottom))))]">
            <header className="flex items-center justify-between px-4 pt-3 pb-2">
              <h2 ref={titleRef} tabIndex={-1} className="text-lg font-semibold outline-none">Asistente</h2>
              <button
                type="button"
                aria-label="Cerrar"
                onClick={() => setOpen(false)}
                className="flex size-11 items-center justify-center rounded-xl active:bg-slate-800"
              >
                <X aria-hidden="true" size={22} />
              </button>
            </header>
            <div ref={listRef} className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto overscroll-contain px-4 pb-2" aria-live="polite">
              {empty ? (
                <div className="flex flex-col gap-2 pt-2">
                  <p className="text-sm text-slate-400">
                    Pídeme una opinión: cómo vas, qué cambió, dónde recortar o si te alcanza para algo. También busco
                    un dato puntual. Solo leo tus datos y el modelo corre en tu servidor.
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
                  {longWait ? 'Revisando tus números. Una opinión puede tardar cerca de un minuto…' : 'Pensando…'}
                </div>
              ) : null}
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
