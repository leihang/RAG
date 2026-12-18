interface BrandProps {
  inverse?: boolean
  compact?: boolean
}

export default function Brand({ inverse = false, compact = false }: BrandProps) {
  return (
    <div className={`ekbs-brand${inverse ? ' ekbs-brand-inverse' : ''}${compact ? ' ekbs-brand-compact' : ''}`}>
      <span className="ekbs-brand-symbol" aria-hidden="true">
        <span />
        <span />
        <span />
        <span />
      </span>
      <span className="ekbs-brand-copy">
        <strong>EKBS</strong>
        <span>企业知识中枢</span>
      </span>
    </div>
  )
}
