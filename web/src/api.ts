import type { InventoryCreatePayload, InventoryItem, InventoryOptions, InventoryResponse, LocationDetail, MovementPlan, Overview, PackingBatchResponse, PackingMode, PackingPlanEntry, PackingSection, QuantityPackingSection, TripDetailResponse, TripListResponse } from './types'

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, {
    ...init,
    headers: { 'Content-Type': 'application/json', ...(init?.headers || {}) },
  })
  if (!response.ok) {
    const body = await response.json().catch(() => ({}))
    throw new Error(body.detail || body.errors?.join(' · ') || `Request failed (${response.status})`)
  }
  return response.json() as Promise<T>
}

interface PackingSelection {
  section: PackingSection
  entry_index: number
  item_id: string
  source: string
  destination: string | null
}

export const api = {
  overview: () => request<Overview>('/api/overview'),
  location: (id: string) => request<LocationDetail>(`/api/locations/${encodeURIComponent(id)}`),
  inventory: () => request<InventoryResponse>('/api/inventory'),
  inventoryOptions: () => request<InventoryOptions>('/api/inventory/options'),
  createInventoryItem: (payload: InventoryCreatePayload) => request<{ item: InventoryItem; applied: boolean }>('/api/inventory/items', {
    method: 'POST',
    body: JSON.stringify({ ...payload, confirmed: true }),
  }),
  trips: () => request<TripListResponse>('/api/trips'),
  trip: (id: string) => request<TripDetailResponse>(`/api/trips/${encodeURIComponent(id)}`),
  changePackingMode: (tripId: string, mode: PackingMode) => request<TripDetailResponse>(`/api/trips/${encodeURIComponent(tripId)}/packing-mode`, {
    method: 'PUT',
    body: JSON.stringify({ mode }),
  }),
  saveQuantitySection: (tripId: string, planId: string, section: PackingSection, entries: PackingPlanEntry[], expectedEntries: PackingPlanEntry[]) => request<TripDetailResponse>(`/api/trips/${encodeURIComponent(tripId)}/quantity-plans/${encodeURIComponent(planId)}/${section}`, {
    method: 'PUT',
    body: JSON.stringify({ entries, expected_entries: expectedEntries }),
  }),
  recordPackedQuantity: (tripId: string, payload: {
    plan_id: string
    section: QuantityPackingSection
    entry_index: number
    expected_entry: PackingPlanEntry
    quantity: number
    expected_quantity: number
    confirm_plan: boolean
  }) => request<TripDetailResponse>(`/api/trips/${encodeURIComponent(tripId)}/quantity-packing`, {
    method: 'PUT',
    body: JSON.stringify({ ...payload, confirmed: true }),
  }),
  recordTripPurchase: (tripId: string, planId: string, purchaseId: string, payload: InventoryCreatePayload) => request<TripDetailResponse>(`/api/trips/${encodeURIComponent(tripId)}/purchases`, {
    method: 'POST',
    body: JSON.stringify({ ...payload, plan_id: planId, purchase_id: purchaseId, confirmed: true }),
  }),
  swapCandidates: (tripId: string, planId: string, itemId: string) => request<InventoryResponse>(`/api/trips/${encodeURIComponent(tripId)}/packing-plans/${encodeURIComponent(planId)}/swap-candidates?item_id=${encodeURIComponent(itemId)}`),
  packBatch: (tripId: string, payload: {
    plan_id: string
    decisions: PackingSelection[]
  }) => request<PackingBatchResponse>(`/api/trips/${encodeURIComponent(tripId)}/packing-batch`, {
    method: 'POST',
    body: JSON.stringify({ ...payload, confirmed: true }),
  }),
  packingAction: (tripId: string, payload: {
    plan_id: string
    section: PackingSection
    entry_index: number
    action: 'pack' | 'swap' | 'remove'
    replacement_item_id?: string
    notes?: string
  }) => request<TripDetailResponse>(`/api/trips/${encodeURIComponent(tripId)}/packing-actions`, {
    method: 'POST',
    body: JSON.stringify({ ...payload, confirmed: true }),
  }),
  addPackingItem: (tripId: string, payload: {
    plan_id: string
    item_id: string
    section?: 'pack' | 'wear_in_transit'
    container?: string
    reason?: string
  }) => request<TripDetailResponse>(`/api/trips/${encodeURIComponent(tripId)}/packing-plan-items`, {
    method: 'POST',
    body: JSON.stringify({ ...payload, confirmed: true }),
  }),
  changePackingContainer: (tripId: string, payload: PackingSelection & {
    plan_id: string
    container: string
  }) => request<TripDetailResponse>(`/api/trips/${encodeURIComponent(tripId)}/packing-plan-containers`, {
    method: 'POST',
    body: JSON.stringify({ ...payload, confirmed: true }),
  }),
  unpackPackingItem: (tripId: string, payload: PackingSelection & {
    plan_id: string
  }) => request<TripDetailResponse>(`/api/trips/${encodeURIComponent(tripId)}/packing-unpack`, {
    method: 'POST',
    body: JSON.stringify({ ...payload, confirmed: true }),
  }),
  transferLuggage: (tripId: string, payload: {
    items: Array<{ item_id: string; source: string }>
    destination: string
    reason: string
  }) => request<TripDetailResponse>(`/api/trips/${encodeURIComponent(tripId)}/luggage-transfer`, {
    method: 'POST',
    body: JSON.stringify({ ...payload, confirmed: true }),
  }),
  previewMove: (payload: {
    item_ids: string[]
    source: string
    destination: string
    reason?: string
    update_preferred?: boolean
  }) => request<{ movement: MovementPlan; requiresConfirmation: boolean }>('/api/movements/preview', {
    method: 'POST',
    body: JSON.stringify(payload),
  }),
  confirmMove: (payload: {
    item_ids: string[]
    source: string
    destination: string
    reason?: string
    update_preferred?: boolean
  }) => request<{ movement: MovementPlan; applied: boolean }>('/api/movements/confirm', {
    method: 'POST',
    body: JSON.stringify({ ...payload, confirmed: true }),
  }),
}
