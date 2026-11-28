interface BackgroundRemovalStatus {
  active: boolean
  message: string
  counts: string
  ready: boolean
  center_ready: boolean
  service_message: string
}

function initBackgroundRemoval() {
  const root = document.getElementById('background-removal')
  if (root?.dataset.active !== 'true' || !root.dataset.pollUrl) {
    return
  }
  const url = root.dataset.pollUrl
  const message = root.querySelector<HTMLElement>('[data-job-message]')
  const counts = root.querySelector<HTMLElement>('[data-job-counts]')
  const serviceMessage = root.querySelector<HTMLElement>(
    '[data-service-message]'
  )
  const button = root.querySelector<HTMLButtonElement>('[data-job-start]')
  const centerButton =
    root.querySelector<HTMLButtonElement>('[data-job-center]')
  const pollError = root.dataset.pollError || ''

  async function poll() {
    try {
      const response = await fetch(url, { cache: 'no-store' })
      if (!response.ok) {
        throw new Error(`Status request failed: ${response.status}`)
      }
      const data: BackgroundRemovalStatus = await response.json()
      if (message) {
        message.textContent = data.message
      }
      if (counts) {
        counts.textContent = data.counts
      }
      if (!data.active) {
        if (serviceMessage) {
          serviceMessage.textContent = data.service_message
        }
        if (button) {
          button.disabled = !data.ready
        }
        if (centerButton) {
          centerButton.disabled = !data.center_ready
        }
        return
      }
    } catch (error) {
      console.error('Could not refresh background removal status', error)
      if (message) {
        message.textContent = pollError
      }
    }
    window.setTimeout(poll, 3000)
  }

  poll()
}

document.addEventListener('DOMContentLoaded', initBackgroundRemoval)
