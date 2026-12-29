import { useRef, type ChangeEvent, type ComponentProps } from 'react'
import { parseAmountInput, regroupAmount, toAmountInput } from '../lib/money'
import { TextField } from './ui'

type Props = Omit<ComponentProps<typeof TextField>, 'value' | 'onChange' | 'type' | 'inputMode'> & {
  value: string
  onValueChange: (value: string) => void
}

/** Characters that are not grouping dots: the caret is kept by counting these, since the dots move. */
const significant = (text: string) => text.replace(/\./g, '').length

/**
 * An amount that shows its thousands as it is typed: "1250000" reads "1.250.000".
 *
 * The decimal key of the iPhone is a comma or a dot depending on its region, so a typed dot becomes the
 * decimal comma. If three digits follow it, it was a thousands dot ("45.000") and is read as one.
 */
export function MoneyField({ value, onValueChange, ...props }: Props) {
  const commaFromDot = useRef(false)

  function handleChange(event: ChangeEvent<HTMLInputElement>) {
    const input = event.target
    const kind = (event.nativeEvent as InputEvent).inputType ?? ''
    const caret = input.selectionStart ?? input.value.length
    let before = input.value.slice(0, caret)
    let after = input.value.slice(caret)
    let next: string

    if (kind === 'insertText' || kind.startsWith('delete')) {
      if (kind === 'insertText' && before.endsWith('.')) {
        const isDecimal = !(before + after).includes(',') && /^\d{0,2}$/.test(after)
        before = before.slice(0, -1) + (isDecimal ? ',' : '')
        if (isDecimal) commaFromDot.current = true
      } else if (kind.startsWith('delete') && regroupAmount(before + after) === value) {
        // Only a grouping dot was deleted, and it would come right back: the digit next to it goes instead.
        if (kind === 'deleteContentForward') after = after.replace(/^\d/, '')
        else before = before.replace(/\d$/, '')
      }
      next = regroupAmount(before + after)
      if (commaFromDot.current && /^-?[1-9][\d.]*,\d{3}$/.test(next)) next = regroupAmount(next.replace(',', ''))
    } else {
      // Pasted or filled in: it is read as a whole, and left as it came when it is not an amount.
      const parsed = parseAmountInput(input.value, { allowNegative: true })
      next = parsed === null ? input.value : toAmountInput(parsed)
      commaFromDot.current = false
    }
    if (!next.includes(',')) commaFromDot.current = false

    let position = next.length
    for (let left = significant(after); left > 0 && position > 0; position--) {
      if (next[position - 1] !== '.') left--
    }
    // Written here and not left to React, which would send the caret to the end.
    input.value = next
    input.setSelectionRange(position, position)
    onValueChange(next)
  }

  return <TextField autoComplete="off" {...props} inputMode="decimal" value={value} onChange={handleChange} />
}
