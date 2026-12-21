import { useEffect, useRef, useState } from 'react'
import { ChevronDown, Download } from 'lucide-react'
import { reportOptions } from './routes'

export function ExportMenu({ deliveries, entries = [], download }) {
  const [open, setOpen] = useState(false)
  const containerRef = useRef()
  const options = reportOptions(deliveries, entries)
  const primary = options[0]

  useEffect(() => {
    function close(event) {
      if (!containerRef.current?.contains(event.target)) setOpen(false)
    }
    function escape(event) {
      if (event.key === 'Escape') setOpen(false)
    }
    document.addEventListener('pointerdown', close)
    document.addEventListener('keydown', escape)
    return () => {
      document.removeEventListener('pointerdown', close)
      document.removeEventListener('keydown', escape)
    }
  }, [])

  function select(option) {
    setOpen(false)
    download(option.path)
  }

  return (
    <div className="organizer-download-split" ref={containerRef}>
      <button className="organizer-download-main" onClick={() => select(primary)}>
        <Download />
        {primary.label}
      </button>
      {options.length > 1 && (
        <button
          className="organizer-download-toggle"
          aria-label="Choose participant export"
          aria-expanded={open}
          aria-haspopup="menu"
          onClick={() => setOpen((value) => !value)}
        >
          <ChevronDown />
        </button>
      )}
      {open && options.length > 1 && (
        <div className="organizer-download-menu" role="menu">
          {options.map((option) => (
            <button key={option.label} role="menuitem" onClick={() => select(option)}>
              <Download />
              <span>{option.label}</span>
            </button>
          ))}
        </div>
      )}
    </div>
  )
}
