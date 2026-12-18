import type { ReactNode } from 'react'

interface PageHeaderProps {
  eyebrow?: string
  title: string
  description?: ReactNode
  extra?: ReactNode
}

export default function PageHeader({ eyebrow, title, description, extra }: PageHeaderProps) {
  return (
    <div className="ekbs-page-heading">
      <div className="ekbs-page-heading-copy">
        {eyebrow ? <span className="ekbs-page-eyebrow">{eyebrow}</span> : null}
        <h1>{title}</h1>
        {description ? <div className="ekbs-page-description">{description}</div> : null}
      </div>
      {extra ? <div className="ekbs-page-heading-extra">{extra}</div> : null}
    </div>
  )
}
