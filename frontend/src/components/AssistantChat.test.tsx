import { act, createEvent, fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiProvider } from '../api/ApiProvider'
import { ApiError } from '../api/client'
import { fakeApi } from '../test/utils'
import { AssistantChat } from './AssistantChat'

function setup(askAssistant: ReturnType<typeof vi.fn>) {
  const api = fakeApi({ askAssistant: askAssistant as never })
  render(
    <ApiProvider api={api}>
      <AssistantChat />
    </ApiProvider>,
  )
  return { user: userEvent.setup(), askAssistant }
}

/** A phone screen of 800 points, where the keyboard covers part of the page. */
function stubViewport() {
  const viewport = Object.assign(new EventTarget(), { height: 800, offsetTop: 0, scale: 1 })
  vi.stubGlobal('visualViewport', viewport)
  vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockReturnValue(800)
  return (change: { height?: number; offsetTop?: number; scale?: number }, event = 'resize') =>
    act(() => {
      Object.assign(viewport, change)
      viewport.dispatchEvent(new Event(event))
    })
}

function hidden() {
  const { style } = screen.getByRole('dialog')
  return ['--hidden-top', '--hidden-bottom', '--sheet-gap'].map((name) => style.getPropertyValue(name))
}

beforeEach(() => {
  vi.stubGlobal('scrollTo', vi.fn())
})

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('the assistant chat', () => {
  it('opens from the floating button and closes again', async () => {
    const { user } = setup(vi.fn())

    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Abrir el asistente' }))
    expect(screen.getByRole('dialog', { name: 'Asistente' })).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Cerrar' }))
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })

  it('sends the question and shows the answer as plain text', async () => {
    const ask = vi.fn(async () => ({ answer: '<b>Gastaste $1.500.000</b>', sql: 'select 1', rows: 1 }))
    const { user } = setup(ask)

    await user.click(screen.getByRole('button', { name: 'Abrir el asistente' }))
    await user.type(screen.getByLabelText('Pregunta'), '¿Cuánto gasté?')
    await user.click(screen.getByRole('button', { name: 'Enviar' }))

    expect(ask).toHaveBeenCalledWith('¿Cuánto gasté?', [])
    // The text is shown as written: markup in an answer is never interpreted.
    expect(await screen.findByText('<b>Gastaste $1.500.000</b>')).toBeInTheDocument()
    expect(document.querySelector('b')).toBeNull()
  })

  it('sends the earlier turns so a follow-up makes sense', async () => {
    const ask = vi.fn(async () => ({ answer: 'Respuesta', sql: null, rows: 0 }))
    const { user } = setup(ask)

    await user.click(screen.getByRole('button', { name: 'Abrir el asistente' }))
    await user.type(screen.getByLabelText('Pregunta'), 'Primera{enter}')
    await screen.findByText('Respuesta')
    await user.type(screen.getByLabelText('Pregunta'), '¿Y la segunda?{enter}')

    await waitFor(() => expect(ask).toHaveBeenCalledTimes(2))
    expect(ask).toHaveBeenLastCalledWith('¿Y la segunda?', [
      { role: 'user', content: 'Primera' },
      { role: 'assistant', content: 'Respuesta' },
    ])
  })

  it('says what went wrong when the assistant cannot answer, and keeps it out of the history', async () => {
    const ask = vi
      .fn()
      .mockRejectedValueOnce(new ApiError(503, 'assistant_unavailable', 'El modelo no está disponible en este momento.'))
      .mockResolvedValue({ answer: 'Ahora sí', sql: null, rows: 0 })
    const { user } = setup(ask)

    await user.click(screen.getByRole('button', { name: 'Abrir el asistente' }))
    await user.type(screen.getByLabelText('Pregunta'), 'Hola{enter}')
    expect(await screen.findByText('El modelo no está disponible en este momento.')).toBeInTheDocument()
    await user.type(screen.getByLabelText('Pregunta'), 'Otra vez{enter}')

    await screen.findByText('Ahora sí')
    expect(ask).toHaveBeenLastCalledWith('Otra vez', [{ role: 'user', content: 'Hola' }])
  })

  it('suggests asking for an opinion', async () => {
    const ask = vi.fn(async () => ({ answer: 'Vas bien', sql: null, rows: 0 }))
    const { user } = setup(ask)

    await user.click(screen.getByRole('button', { name: 'Abrir el asistente' }))
    await user.click(screen.getByRole('button', { name: '¿Qué opinas de mis finanzas este mes?' }))

    expect(ask).toHaveBeenCalledWith('¿Qué opinas de mis finanzas este mes?', [])
    expect(await screen.findByText('Vas bien')).toBeInTheDocument()
  })

  it('explains the wait when an answer takes long', async () => {
    vi.useFakeTimers()
    try {
      setup(vi.fn(() => new Promise(() => {})))
      fireEvent.click(screen.getByRole('button', { name: 'Abrir el asistente' }))
      fireEvent.click(screen.getByRole('button', { name: '¿En qué podría recortar?' }))
      expect(screen.getByRole('status')).toHaveTextContent('Pensando…')

      act(() => void vi.advanceTimersByTime(8000))

      expect(screen.getByRole('status')).toHaveTextContent('Revisando tus números')
    } finally {
      vi.useRealTimers()
    }
  })

  it('does not send an empty question', async () => {
    const { user, askAssistant } = setup(vi.fn())

    await user.click(screen.getByRole('button', { name: 'Abrir el asistente' }))

    expect(screen.getByRole('button', { name: 'Enviar' })).toBeDisabled()
    expect(askAssistant).not.toHaveBeenCalled()
  })

  it('fits above the keyboard, whether it covers the page or moves it up', async () => {
    const change = stubViewport()
    const { user } = setup(vi.fn())
    await user.click(screen.getByRole('button', { name: 'Abrir el asistente' }))
    expect(hidden()).toEqual(['0px', '0px', ''])

    change({ height: 450 })
    expect(hidden()).toEqual(['0px', '350px', '0.75rem'])
    change({ offsetTop: 350 }, 'scroll')
    expect(hidden()).toEqual(['350px', '0px', '0.75rem'])

    change({ height: 800, offsetTop: 0 })
    expect(hidden()).toEqual(['0px', '0px', ''])
  })

  it('does not take a zoomed page for a keyboard', async () => {
    const change = stubViewport()
    const { user } = setup(vi.fn())
    await user.click(screen.getByRole('button', { name: 'Abrir el asistente' }))

    change({ height: 400, offsetTop: 100, scale: 2 })

    expect(hidden()).toEqual(['0px', '0px', ''])
  })

  it('shows the newest message when the keyboard opens and when an answer arrives', async () => {
    const change = stubViewport()
    vi.spyOn(HTMLElement.prototype, 'scrollHeight', 'get').mockReturnValue(3000)
    const { user } = setup(vi.fn(async () => ({ answer: 'Respuesta', sql: null, rows: 0 })))
    await user.click(screen.getByRole('button', { name: 'Abrir el asistente' }))
    await user.type(screen.getByLabelText('Pregunta'), 'Hola{enter}')
    const list = (await screen.findByText('Respuesta')).parentElement!
    expect(list.scrollTop).toBe(3000)

    list.scrollTop = 100
    change({ height: 450 })
    expect(list.scrollTop).toBe(3000)

    // Reading older messages with the keyboard already open.
    list.scrollTop = 100
    change({ offsetTop: 20 }, 'scroll')
    expect(list.scrollTop).toBe(100)
  })

  it('keeps the page still while it is open and puts it back on close', async () => {
    const scrollTo = vi.fn()
    vi.stubGlobal('scrollTo', scrollTo)
    vi.stubGlobal('scrollY', 480)
    const { user } = setup(vi.fn())

    await user.click(screen.getByRole('button', { name: 'Abrir el asistente' }))
    expect(document.body).toHaveStyle({ position: 'fixed', top: '-480px' })
    const title = screen.getByRole('heading', { name: 'Asistente' })
    const drag = createEvent.touchMove(title, { touches: [{ clientY: 10 }] })
    fireEvent(title, drag)
    expect(drag.defaultPrevented).toBe(true)

    await user.click(screen.getByRole('button', { name: 'Cerrar' }))
    expect(document.body.style.position).toBe('')
    expect(scrollTo).toHaveBeenCalledWith(0, 480)
  })

  it('focuses the input with a mouse, and the title on a touch screen so the keyboard stays down', async () => {
    const { user } = setup(vi.fn())
    await user.click(screen.getByRole('button', { name: 'Abrir el asistente' }))
    expect(screen.getByLabelText('Pregunta')).toHaveFocus()
    await user.click(screen.getByRole('button', { name: 'Cerrar' }))

    vi.stubGlobal('matchMedia', (query: string) => ({ matches: query === '(pointer: coarse)' }))
    await user.click(screen.getByRole('button', { name: 'Abrir el asistente' }))
    expect(screen.getByRole('heading', { name: 'Asistente' })).toHaveFocus()
  })
})
