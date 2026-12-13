import type { PackingPlan, PackingPlanEntry, TripDetailResponse } from './types'

const ACTIVE_EXECUTION_STATUSES = new Set(['preparing', 'in_progress', 'reconciling'])

function activeTripExecution(detail: TripDetailResponse) {
  return [...detail.executions]
    .reverse()
    .find(value => ACTIVE_EXECUTION_STATUSES.has(value.status))
}

function visiblePackingPlan(detail: TripDetailResponse): PackingPlan | undefined {
  const latest = detail.plans.at(-1)
  if (latest?.mode === 'quantity') return latest
  const sameMode = detail.plans.filter(value => value.mode === latest?.mode)
  const latestDraft = [...sameMode].reverse().find(value => value.status === 'draft')
  if (latestDraft) return latestDraft
  const activeExecution = activeTripExecution(detail)
  if (activeExecution) {
    const executionPlan = sameMode.find(value => value.id === activeExecution.packing_plan)
    if (executionPlan) return executionPlan
  }
  return latest
}

export type PackingRowStatus = 'proposed' | 'unpacked' | 'swapped' | 'packed' | 'removed'

// Index applied actions once per snapshot. A quantity row can have the same
// section and index as a physical decision without referring to its item.
export function packingView(detail: TripDetailResponse | null) {
  const plan = detail ? visiblePackingPlan(detail) : undefined
  const execution = detail && (activeTripExecution(detail) ?? detail.executions.find(value => value.packing_plan === plan?.id))
  const itemMap = new Map(detail?.items.map(item => [item.id, item]))
  const luggage = new Set(detail?.containers.map(container => container.id))
  const contents = detail?.items.filter(item => luggage.has(item.currentLocation)) ?? []
  const packed = new Set<string>()
  const returnSources = new Map<string, string>()
  const outcomes = new Map<string, string>()
  const replacements = new Map<string, string>()

  for (const action of execution?.actions ?? []) {
    if (action.states.at(-1)?.status !== 'applied' || action.packing_plan) continue
    if (action.kind === 'packed' && action.item) {
      packed.add(action.item)
      if (action.source && !luggage.has(action.source)) returnSources.set(action.item, action.source)
    }
    if (execution?.packing_plan !== plan?.id) continue
    if (action.decision) outcomes.set(action.decision, action.kind)
    const prefix = 'Replacement for '
    if (action.kind === 'packed' && action.item && action.description?.startsWith(prefix)) {
      replacements.set(action.description.slice(prefix.length), action.item)
    }
  }

  function statusFor(entry: PackingPlanEntry, decision: string): PackingRowStatus {
    if (replacements.has(decision)) return 'swapped'
    const item = entry.item && itemMap.get(entry.item)
    if (item && packed.has(item.id)) return luggage.has(item.currentLocation) ? 'packed' : 'unpacked'
    return outcomes.get(decision) === 'rejected' ? 'removed' : 'proposed'
  }

  const packRows = plan?.sections.pack.map((entry, index) => ({
    entry, index, status: statusFor(entry, `pack:${index + 1}`),
  })) ?? []
  const packedCount = packRows.filter(row => row.status === 'packed').length
  return { plan, execution, itemMap, contents, statusFor, packRows, packedCount, returnSources, replacements }
}
