import { useState, type FormEvent } from 'react'
import { PackageCheck, Pencil, Plus, Trash2 } from 'lucide-react'
import type { LocationSummary, PackingPlan, PackingPlanEntry, PackingSection, QuantityPackingSection } from './types'

interface PackedCountEdit {
  section: QuantityPackingSection
  index: number
  entry: PackingPlanEntry
  previous: number
  quantity: number
}

interface QuantityPackingProps {
  plan: PackingPlan
  labels: Record<PackingSection, string>
  containers: LocationSummary[]
  query: string
  busy: boolean
  editable: boolean
  packedCounts: Record<string, number>
  error: string | null
  onClearError: () => void
  onSave: (section: PackingSection, entries: PackingPlanEntry[]) => Promise<boolean>
  onRecord: (edit: PackedCountEdit) => Promise<boolean>
}

const emptyEntry: PackingPlanEntry = {
  item: null, requirement: '', quantity: 1, reason: '', container: null,
  leg: null, source: null, destination: null,
}

function categoryLabel(value: string | null) {
  const label = (value || '').replaceAll('_', ' ')
  return label.charAt(0).toUpperCase() + label.slice(1)
}

export function QuantityPacking({ plan, labels, containers, query, busy, editable, packedCounts, error, onClearError, onSave, onRecord }: QuantityPackingProps) {
  const [section, setSection] = useState<PackingSection>('pack')
  const [editing, setEditing] = useState<{ index: number; entry: PackingPlanEntry } | null>(null)
  const [packedEdit, setPackedEdit] = useState<PackedCountEdit | null>(null)
  const entries = plan.sections[section]
  const trackPacking = section === 'pack' || section === 'optional'
  const needle = query.trim().toLowerCase()
  const requirement = editing?.entry.requirement?.trim().toLowerCase().replace(/[\s-]+/g, '_') || ''
  const validCategory = /^[a-z][a-z0-9_]*$/.test(requirement)
  const visible = entries.map((entry, index) => ({ entry, index })).filter(({ entry }) => (
    `${categoryLabel(entry.requirement)} ${entry.reason}`.toLowerCase().includes(needle)
  ))

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (!editing || !validCategory) return
    const entry = { ...editing.entry, requirement, reason: editing.entry.reason.trim() }
    const updated = [...entries]
    updated[editing.index] = entry
    if (await onSave(section, updated)) setEditing(null)
  }

  return (
    <section className="packing-surface">
      <nav className="packing-section-tabs" aria-label="Packing plan sections">
        {(Object.keys(labels) as PackingSection[]).map(value => (
          <button key={value} type="button" disabled={busy} className={section === value ? 'active' : ''} aria-pressed={section === value} onClick={() => { setSection(value); setEditing(null) }}>
            <span>{labels[value]}</span><strong>{plan.sections[value].reduce((sum, entry) => sum + entry.quantity, 0)}</strong>
          </button>
        ))}
      </nav>
      <div className="packing-list">
        <div className="packing-list-head">
          <span className="packing-list-title">{labels[section]} · Quantities</span>
          {editable && <div className="packing-batch-controls"><button type="button" disabled={busy || Boolean(editing)} onClick={() => setEditing({ index: entries.length, entry: emptyEntry })}><Plus size={14} /> Add quantity</button></div>}
        </div>
        {plan.notes && <details className="quantity-notes"><summary>Plan notes</summary><p>{plan.notes}</p></details>}
        {editing && <form className="quantity-form" onSubmit={event => void submit(event)}>
          <label className="dialog-field">Category<input required autoFocus placeholder="e.g. T-shirts" value={editing.entry.requirement ?? ''} onChange={event => setEditing({ ...editing, entry: { ...editing.entry, requirement: event.target.value } })} /></label>
          <label className="dialog-field">Quantity<input required type="number" min={1} step={1} value={Number.isNaN(editing.entry.quantity) ? '' : editing.entry.quantity} onChange={event => setEditing({ ...editing, entry: { ...editing.entry, quantity: event.target.valueAsNumber } })} /></label>
          {section !== 'wear_in_transit' && <label className="dialog-field">Bag<select value={editing.entry.container ?? ''} onChange={event => setEditing({ ...editing, entry: { ...editing.entry, container: event.target.value || null } })}><option value="">Any bag</option>{containers.map(container => <option key={container.id} value={container.id}>{container.name}</option>)}</select></label>}
          <label className="dialog-field quantity-reason">Reason<input required value={editing.entry.reason} onChange={event => setEditing({ ...editing, entry: { ...editing.entry, reason: event.target.value } })} placeholder="e.g. Plan for one mid-trip wash" /></label>
          <div className="packing-item-actions">
            <button type="button" disabled={busy} onClick={() => setEditing(null)}>Cancel</button>
            <button type="submit" disabled={busy || !validCategory || !editing.entry.reason.trim()}>Save quantity</button>
          </div>
        </form>}
        {visible.map(({ entry, index }) => {
          const packed = packedCounts[`${section}:${index + 1}`] ?? 0
          const name = categoryLabel(entry.requirement)
          return (
          <article className="packing-item" key={index}>
            <span className="quantity-amount" aria-label={`Quantity ${entry.quantity}`}>{entry.quantity}</span>
            <div className="packing-item-copy">
              <div><strong>{name}</strong>{trackPacking && <span className={`packing-state${packed >= entry.quantity ? ' packed' : ''}`}>{packed} / {entry.quantity} packed</span>}</div>
              {entry.container && <small>{containers.find(container => container.id === entry.container)?.name || entry.container}</small>}
              <p>{entry.reason}</p>
            </div>
            {editable && <div className="packing-item-actions">
              {trackPacking && <button type="button" className="pack-now" disabled={busy || Boolean(editing)} aria-label={packed ? `Edit packed count for ${name}` : `Mark ${name} packed`}
                onClick={() => { onClearError(); setPackedEdit({ section, index, entry, previous: packed, quantity: packed ? Math.min(packed, entry.quantity) : entry.quantity }) }}>
                <PackageCheck size={15} /> {packed ? 'Edit packed count' : 'Mark packed'}
              </button>}
              <button type="button" disabled={busy || Boolean(editing)} aria-label={`Edit ${name}`} onClick={() => setEditing({ index, entry })}><Pencil size={15} /></button>
              <button type="button" disabled={busy || Boolean(editing)} aria-label={`Remove ${name}`} onClick={() => void onSave(section, entries.filter((_, position) => position !== index))}><Trash2 size={15} /></button>
            </div>}
          </article>
          )
        })}
        {!visible.length && !editing && <div className="packing-list-empty">{needle ? 'No quantities match your search.' : 'No quantities in this section.'}</div>}
      </div>
      {packedEdit && <div className="modal-backdrop" role="presentation">
        <form className="move-dialog" role="dialog" aria-modal="true" aria-labelledby="packed-quantity-title" onSubmit={async event => {
          event.preventDefault()
          if (await onRecord(packedEdit)) setPackedEdit(null)
        }}>
          <div className="dialog-icon"><PackageCheck /></div>
          <div><small>{categoryLabel(packedEdit.entry.requirement)}</small><h2 id="packed-quantity-title">Confirm packed count</h2></div>
          <label className="dialog-field">Number packed out of {packedEdit.entry.quantity}
            <input autoFocus required type="number" min={0} max={packedEdit.entry.quantity} step={1}
              value={Number.isNaN(packedEdit.quantity) ? '' : packedEdit.quantity}
              onChange={event => setPackedEdit({ ...packedEdit, quantity: event.target.valueAsNumber })} disabled={busy} />
          </label>
          {error && <div className="dialog-error" role="alert">{error}</div>}
          <div className="dialog-actions">
            <button type="button" disabled={busy} onClick={() => { setPackedEdit(null); onClearError() }}>Cancel</button>
            <button type="submit" className="confirm" disabled={busy || packedEdit.quantity === packedEdit.previous}>
              {plan.status === 'draft' ? 'Confirm plan and count' : 'Confirm count'}
            </button>
          </div>
        </form>
      </div>}
    </section>
  )
}
