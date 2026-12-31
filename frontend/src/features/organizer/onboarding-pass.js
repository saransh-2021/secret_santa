import { encodeQrMatrix } from './qr-code'

const CARD_COLORS = Object.freeze({
  wine: '#4a161c',
  cream: '#fbf6ec',
  gold: '#c89a4b',
  ink: '#261b18',
  muted: '#6d5a50',
})

function filenameFor(onboarding) {
  return `secret-santa-${onboarding.role}-${onboarding.username}-pass.png`
}

function drawQr(context, matrix, left, top, moduleSize) {
  const zone = moduleSize * 4
  context.fillStyle = '#ffffff'
  context.fillRect(
    left - zone,
    top - zone,
    matrix.size * moduleSize + zone * 2,
    matrix.size * moduleSize + zone * 2,
  )
  context.fillStyle = '#000000'
  matrix.modules.forEach((row, rowIndex) => {
    row.forEach((value, columnIndex) => {
      if (value) {
        context.fillRect(
          left + columnIndex * moduleSize,
          top + rowIndex * moduleSize,
          moduleSize,
          moduleSize,
        )
      }
    })
  })
}

function canvasBlob(canvas) {
  if (typeof canvas.toBlob !== 'function') return Promise.resolve(null)
  return new Promise((resolve) => {
    canvas.toBlob((blob) => resolve(blob), 'image/png')
  })
}

export async function renderOnboardingPassPng(onboarding, eventTitle = 'Secret Santa') {
  const filename = filenameFor(onboarding)
  const canvas = document.createElement('canvas')
  canvas.width = 880
  canvas.height = onboarding.provisioning_uri ? 720 : 560
  const context = canvas.getContext('2d')
  if (!context) throw new Error('PNG rendering is unavailable in this browser.')

  context.fillStyle = CARD_COLORS.cream
  context.fillRect(0, 0, canvas.width, canvas.height)
  context.fillStyle = CARD_COLORS.wine
  context.fillRect(0, 0, canvas.width, 140)
  context.strokeStyle = CARD_COLORS.gold
  context.lineWidth = 6
  context.strokeRect(3, 3, canvas.width - 6, canvas.height - 6)
  context.fillStyle = '#ffffff'
  context.font = '600 34px sans-serif'
  context.fillText(eventTitle, 56, 66)
  context.fillStyle = CARD_COLORS.gold
  context.font = '600 22px sans-serif'
  context.fillText('Official Organizer Pass', 56, 108)

  context.fillStyle = CARD_COLORS.ink
  context.font = '600 30px sans-serif'
  context.fillText(onboarding.role_label, 56, 198)
  context.fillStyle = CARD_COLORS.muted
  context.font = '20px sans-serif'
  context.fillText(`Portal: ${onboarding.portal_path}`, 56, 246)
  context.fillText(`Username: ${onboarding.username}`, 56, 282)
  if (onboarding.pin) context.fillText(`One-time PIN: ${onboarding.pin}`, 56, 318)

  if (onboarding.provisioning_uri) {
    const matrix = encodeQrMatrix(onboarding.provisioning_uri)
    const moduleSize = Math.max(1, Math.floor(360 / (matrix.size + 8)))
    const qrSize = matrix.size * moduleSize
    drawQr(context, matrix, (canvas.width - qrSize) / 2, 352, moduleSize)
    context.fillStyle = CARD_COLORS.ink
    context.font = '600 18px monospace'
    context.textAlign = 'center'
    context.fillText(`Manual key: ${onboarding.mfa_secret}`, canvas.width / 2, 688)
    context.textAlign = 'start'
  } else {
    context.fillStyle = CARD_COLORS.wine
    context.font = '600 22px sans-serif'
    context.fillText('Sign in with Username + PIN (no Authenticator required)', 56, 402)
  }

  const dataUrl = canvas.toDataURL('image/png')
  if (!dataUrl.startsWith('data:image/png')) {
    throw new Error('The onboarding pass could not be rendered as PNG.')
  }
  const blob = await canvasBlob(canvas)
  return { dataUrl, blob, filename }
}
