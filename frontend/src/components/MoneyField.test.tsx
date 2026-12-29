import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { useState } from 'react'
import { describe, expect, it } from 'vitest'
import { MoneyField } from './MoneyField'

function setup(initial = '') {
  function Host() {
    const [value, setValue] = useState(initial)
    return <MoneyField label="Monto" value={value} onValueChange={setValue} />
  }
  render(<Host />)
  return { input: screen.getByLabelText<HTMLInputElement>('Monto'), user: userEvent.setup() }
}

describe('MoneyField', () => {
  it.each([
    ['999', '999'],
    ['1250000', '1.250.000'],
    ['1.250.000', '1.250.000'],
    ['45.000', '45.000'],
    ['1234,50', '1.234,50'],
    ['1234.50', '1.234,50'],
    ['12.5', '12,5'],
    ['-50000', '-50.000'],
    ['1,234', '1,234'],
  ])('typing %s shows %s', async (typed, shown) => {
    const { input, user } = setup()
    await user.type(input, typed)
    expect(input).toHaveValue(shown)
  })

  it('regroups when digits are deleted, and never turns a thousands dot into decimals', async () => {
    const { input, user } = setup('1.234')
    await user.type(input, '{Backspace}')
    expect(input).toHaveValue('123')
  })

  it('keeps the caret in place when editing in the middle', async () => {
    const { input, user } = setup('1.234.567')
    await user.type(input, '9', { initialSelectionStart: 3, initialSelectionEnd: 3 })
    expect(input).toHaveValue('12.934.567')
    expect(input.selectionStart).toBe(4)
  })

  it('deletes the digit next to a grouping dot when the dot is deleted', async () => {
    const { input, user } = setup('1.234.567')
    await user.type(input, '{Backspace}', { initialSelectionStart: 6, initialSelectionEnd: 6 })
    expect(input).toHaveValue('123.567')
  })

  it('reads a pasted amount as a whole', async () => {
    const { input, user } = setup()
    await user.click(input)
    await user.paste('$ 1250000.50')
    expect(input).toHaveValue('1.250.000,50')
  })
})
