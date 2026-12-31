import secretSantaLogo from '../../assets/brand/secret-santa.svg'

export function BrandMark({ compact = false, className = '' }) {
  return (
    <img
      className={['brand-mark', compact && 'brand-mark-compact', className]
        .filter(Boolean)
        .join(' ')}
      src={secretSantaLogo}
      alt=""
    />
  )
}
