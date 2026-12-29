/** Below this, what covers the page is a browser toolbar or the bar of a hardware keyboard. */
const MIN_KEYBOARD = 120

/** Keeps the page still behind a dialog in which only `list` scrolls. Returns the function that puts it back. */
export function lockPage(dialog: HTMLElement, list: HTMLElement): () => void {
  const { style } = document.body
  const root = document.documentElement.style
  const top = window.scrollY
  // iOS still scrolls a body with only `overflow: hidden`.
  Object.assign(style, { position: 'fixed', top: `${-top}px`, left: '0', right: '0', overflow: 'hidden' })
  // An installed app on iOS loses the height of the status bar at the bottom when its page is shorter than the screen.
  root.minHeight = 'calc(100% + env(safe-area-inset-top))'
  // With the keyboard open, iOS moves even a fixed page, and `touch-action` does not stop it.
  const onTouchMove = (event: TouchEvent) => {
    const scrolls = list.contains(event.target as Node) && list.scrollHeight > list.clientHeight
    if (event.touches.length === 1 && !scrolls) event.preventDefault()
  }
  dialog.addEventListener('touchmove', onTouchMove, { passive: false })
  return () => {
    dialog.removeEventListener('touchmove', onTouchMove)
    Object.assign(style, { position: '', top: '', left: '', right: '', overflow: '' })
    root.minHeight = ''
    window.scrollTo(0, top)
  }
}

/**
 * Gives a full screen dialog the part of it that can be seen, as `--hidden-top` and `--hidden-bottom`. iOS does not
 * shrink the page for the keyboard: it covers the page or moves it up. `--sheet-gap` is set while the keyboard is
 * open. The end of `list` stays in view. Returns the function that stops it.
 */
export function followKeyboard(dialog: HTMLElement, list: HTMLElement): () => void {
  const viewport = window.visualViewport
  if (!viewport) return () => {}
  let open = false
  const update = () => {
    const zoomed = viewport.scale > 1.01
    const height = dialog.clientHeight
    const top = zoomed ? 0 : Math.max(0, viewport.offsetTop)
    const bottom = zoomed ? 0 : Math.max(0, height - top - viewport.height)
    const wasOpen = open
    open = top + bottom > MIN_KEYBOARD
    const atEnd = list.scrollHeight - list.scrollTop - list.clientHeight < 40
    dialog.style.setProperty('--hidden-top', `${top}px`)
    dialog.style.setProperty('--hidden-bottom', `${bottom}px`)
    if (open) dialog.style.setProperty('--sheet-gap', '0.75rem')
    else dialog.style.removeProperty('--sheet-gap')
    if (atEnd || (open && !wasOpen)) list.scrollTop = list.scrollHeight
  }
  update()
  viewport.addEventListener('resize', update)
  viewport.addEventListener('scroll', update)
  return () => {
    viewport.removeEventListener('resize', update)
    viewport.removeEventListener('scroll', update)
  }
}
