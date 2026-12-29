import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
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

  it('does not send an empty question', async () => {
    const { user, askAssistant } = setup(vi.fn())

    await user.click(screen.getByRole('button', { name: 'Abrir el asistente' }))

    expect(screen.getByRole('button', { name: 'Enviar' })).toBeDisabled()
    expect(askAssistant).not.toHaveBeenCalled()
  })
})
