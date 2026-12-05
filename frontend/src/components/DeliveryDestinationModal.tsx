import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { ApiError } from '../api/client'
import {
  fetchShippingPoints,
  type DeliveryShippingParams,
  type ShippingPoint,
} from '../api/assembly'
import './AssemblyModal.css'
import './DeliveryDestinationModal.css'

export type DeliveryDateOffset = 0 | 1 | 2

export type DeliveryDestinationPrefs = {
  city: string
  shippingPointId: number | null
  dateOffset: DeliveryDateOffset
  destinationTab: 'sc' | 'pp'
}

type Props = {
  sellerId: number
  title: string
  message: string
  wbSupplyId?: string
  ordersCount?: number
  initialPrefs?: DeliveryDestinationPrefs
  onConfirm: (params: DeliveryShippingParams) => void
  onClose: () => void
  loading?: boolean
}

const STORAGE_KEY = (sellerId: number) => `wb-delivery-shipping-v8-${sellerId}`
const POLL_INTERVAL_MS = 4000
const MAX_POLL_ATTEMPTS = 30

const DEFAULT_PREFS: DeliveryDestinationPrefs = {
  city: 'МКАД + 50 км',
  shippingPointId: null,
  dateOffset: 0,
  destinationTab: 'sc',
}

function readPrefs(sellerId: number): DeliveryDestinationPrefs {
  try {
    const raw = localStorage.getItem(STORAGE_KEY(sellerId))
    if (!raw) return DEFAULT_PREFS
    const parsed = JSON.parse(raw) as Partial<DeliveryDestinationPrefs>
    return {
      city: typeof parsed.city === 'string' && parsed.city.trim()
        ? parsed.city.trim()
        : DEFAULT_PREFS.city,
      shippingPointId:
        typeof parsed.shippingPointId === 'number' ? parsed.shippingPointId : null,
      dateOffset: ([0, 1, 2] as const).includes(parsed.dateOffset as DeliveryDateOffset)
        ? (parsed.dateOffset as DeliveryDateOffset)
        : 0,
      destinationTab: parsed.destinationTab === 'pp' ? 'pp' : 'sc',
    }
  } catch {
    return DEFAULT_PREFS
  }
}

export function writeDeliveryPrefs(sellerId: number, prefs: DeliveryDestinationPrefs) {
  localStorage.setItem(STORAGE_KEY(sellerId), JSON.stringify(prefs))
}

function formatShippingDate(offset: DeliveryDateOffset): string {
  const date = new Date()
  date.setHours(12, 0, 0, 0)
  date.setDate(date.getDate() + offset)
  const y = date.getFullYear()
  const m = String(date.getMonth() + 1).padStart(2, '0')
  const d = String(date.getDate()).padStart(2, '0')
  return `${y}-${m}-${d}`
}

function formatPointLabel(point: ShippingPoint): string {
  const city = point.city ? `${point.city}, ` : ''
  return `#${point.id} · ${city}${point.name} — ${point.address}`
}

function resolvePreferredPointId(
  points: ShippingPoint[],
  preferredId: number | null | undefined,
): number | '' {
  if (points.length === 0) return ''
  if (preferredId != null && points.some((point) => point.id === preferredId)) {
    return preferredId
  }
  return ''
}

function normalizeSearch(value: string): string {
  return value.trim().toLowerCase().replace(/ё/g, 'е')
}

function isShippingPointsLoadingError(err: unknown): boolean {
  return err instanceof ApiError && err.code === 'shipping_points_loading'
}

function isPpOfficeType(officeType: string | undefined): boolean {
  const token = (officeType || '').trim().toLowerCase()
  return token === 'pp' || token === 'pvz' || token === 'ppl'
}

export function DeliveryDestinationModal({
  sellerId,
  title,
  message,
  wbSupplyId,
  ordersCount,
  initialPrefs,
  onConfirm,
  onClose,
  loading = false,
}: Props) {
  const saved = useMemo(
    () => initialPrefs ?? readPrefs(sellerId),
    [initialPrefs, sellerId],
  )
  const [city, setCity] = useState(saved.city)
  const [dateOffset, setDateOffset] = useState<DeliveryDateOffset>(saved.dateOffset)
  const [destinationTab, setDestinationTab] = useState<'sc' | 'pp'>(saved.destinationTab)
  const [selectedPointId, setSelectedPointId] = useState<number | ''>(
    saved.shippingPointId ?? '',
  )
  const [scPoints, setScPoints] = useState<ShippingPoint[]>([])
  const [ppPoints, setPpPoints] = useState<ShippingPoint[]>([])
  const [pointsLoading, setPointsLoading] = useState(false)
  const [pointsError, setPointsError] = useState('')
  const [pointsPolling, setPointsPolling] = useState(false)
  const [searchQuery, setSearchQuery] = useState('')
  const [cargoBoxCount, setCargoBoxCount] = useState(1)
  const pollAttemptRef = useRef(0)
  const pollTimerRef = useRef<number | null>(null)

  const points = destinationTab === 'pp' ? ppPoints : scPoints

  const maxCargoBoxes = useMemo(() => {
    if (!ordersCount || ordersCount < 1) return undefined
    return Math.max(1, Math.floor(ordersCount / 2))
  }, [ordersCount])

  useEffect(() => {
    if (destinationTab === 'pp' && maxCargoBoxes != null && cargoBoxCount > maxCargoBoxes) {
      setCargoBoxCount(maxCargoBoxes)
    }
  }, [destinationTab, maxCargoBoxes, cargoBoxCount])

  const selectedPoint = useMemo(
    () => points.find((point) => point.id === selectedPointId) ?? null,
    [points, selectedPointId],
  )

  const visiblePoints = useMemo(() => {
    const query = normalizeSearch(searchQuery)
    if (!query) return points
    return points.filter((point) => {
      const haystack = normalizeSearch(
        `${point.city} ${point.name} ${point.address}`,
      )
      return haystack.includes(query)
    })
  }, [points, searchQuery])

  const clearPollTimer = useCallback(() => {
    if (pollTimerRef.current != null) {
      window.clearTimeout(pollTimerRef.current)
      pollTimerRef.current = null
    }
  }, [])

  const loadPoints = useCallback(
    async (options?: {
      preferredPointId?: number | null
      refresh?: boolean
      silent?: boolean
    }) => {
      const silent = options?.silent ?? false
      if (!silent) {
        setPointsLoading(true)
        setPointsError('')
      }
      try {
        if (!wbSupplyId?.trim()) {
          setPointsError('Не указана поставка WB — откройте «В доставку» из карточки поставки.')
          return false
        }
        const result = await fetchShippingPoints(sellerId, {
          scope: 'all_sc',
          wb_supply_id: wbSupplyId,
          shipping_date: formatShippingDate(dateOffset),
          refresh: options?.refresh,
        })
        const loadedSc = result.shipping_points_sc ?? result.shipping_points ?? []
        const loadedPp = result.shipping_points_pp ?? []
        setCity(result.city || 'МКАД + 50 км')
        setScPoints(loadedSc)
        setPpPoints(loadedPp)
        pollAttemptRef.current = 0
        setPointsPolling(false)
        clearPollTimer()

        const active = destinationTab === 'pp' ? loadedPp : loadedSc
        if (active.length === 0 && loadedSc.length === 0 && loadedPp.length === 0) {
          setPointsError('WB не вернул пункты отгрузки в зоне МКАД + 50 км')
          setSelectedPointId('')
          return false
        }

        setSelectedPointId((current) => {
          if (current !== '' && active.some((point) => point.id === current)) {
            return current
          }
          return resolvePreferredPointId(
            active,
            options?.preferredPointId ?? saved.shippingPointId,
          )
        })
        setPointsError('')
        return true
      } catch (err) {
        if (isShippingPointsLoadingError(err)) {
          setScPoints([])
          setPpPoints([])
          setSelectedPointId('')
          setPointsPolling(true)
          setPointsError(
            'Список пунктов подгружается в фоне — CRM обновит автоматически…',
          )
          return false
        }
        setScPoints([])
        setPpPoints([])
        setSelectedPointId('')
        setPointsPolling(false)
        pollAttemptRef.current = 0
        clearPollTimer()
        setPointsError(err instanceof Error ? err.message : 'Ошибка загрузки пунктов отгрузки')
        return false
      } finally {
        if (!silent) {
          setPointsLoading(false)
        }
      }
    },
    [sellerId, wbSupplyId, saved.shippingPointId, clearPollTimer, destinationTab, dateOffset],
  )

  useEffect(() => {
    void loadPoints({ preferredPointId: saved.shippingPointId })
    return () => {
      clearPollTimer()
    }
  }, [loadPoints, saved.shippingPointId, clearPollTimer])

  useEffect(() => {
    setSelectedPointId((current) => {
      if (current !== '' && points.some((point) => point.id === current)) {
        return current
      }
      return ''
    })
  }, [destinationTab, points])

  useEffect(() => {
    if (!pointsPolling || pointsLoading) return

    if (pollAttemptRef.current >= MAX_POLL_ATTEMPTS) {
      setPointsPolling(false)
      setPointsError(
        'Список не загрузился — нажмите «Обновить список» или подождите минуту после «На сборку».',
      )
      return
    }

    pollTimerRef.current = window.setTimeout(() => {
      pollAttemptRef.current += 1
      const forceRefresh = pollAttemptRef.current >= 8
      void loadPoints({
        preferredPointId: saved.shippingPointId,
        refresh: forceRefresh,
        silent: true,
      })
    }, POLL_INTERVAL_MS)

    return () => {
      clearPollTimer()
    }
  }, [pointsPolling, pointsLoading, loadPoints, saved.shippingPointId, clearPollTimer])

  function handleConfirm() {
    if (selectedPointId === '' || !Number.isFinite(selectedPointId)) {
      setPointsError('Выберите пункт отгрузки')
      return
    }
    const pvz = destinationTab === 'pp' || isPpOfficeType(selectedPoint?.officeType)
    if (pvz) {
      if (!Number.isFinite(cargoBoxCount) || cargoBoxCount < 1) {
        setPointsError('Укажите число коробов (грузомест)')
        return
      }
      if (maxCargoBoxes != null && cargoBoxCount > maxCargoBoxes) {
        setPointsError(`WB разрешает не больше ${maxCargoBoxes} коробов для этой поставки`)
        return
      }
    }
    const prefs: DeliveryDestinationPrefs = {
      city,
      shippingPointId: selectedPointId,
      dateOffset,
      destinationTab: pvz ? 'pp' : 'sc',
    }
    writeDeliveryPrefs(sellerId, prefs)
    onConfirm({
      shipping_point_id: selectedPointId,
      shipping_date: formatShippingDate(dateOffset),
      shipping_type: 'selfShipping',
      cargo_box_count: pvz ? cargoBoxCount : undefined,
      shipping_point_office_type: pvz
        ? (selectedPoint?.officeType || 'pp')
        : (selectedPoint?.officeType || 'sc'),
    })
  }

  const dateLabels: Array<{ offset: DeliveryDateOffset; label: string }> = [
    { offset: 0, label: 'Сегодня' },
    { offset: 1, label: 'Завтра' },
    { offset: 2, label: 'Послезавтра' },
  ]

  const confirmLabel = destinationTab === 'pp'
    ? 'Создать короба и в доставку'
    : 'Подтвердить и печать QR'

  return (
    <div className="assembly-modal-backdrop" role="presentation" onClick={onClose}>
      <div
        className="assembly-modal delivery-destination-modal"
        role="dialog"
        aria-labelledby="delivery-destination-title"
        onClick={(e) => e.stopPropagation()}
      >
        <h2 id="delivery-destination-title">{title}</h2>
        <p className="assembly-modal__message delivery-destination-modal__message">{message}</p>

        <div className="delivery-destination-modal__type-row">
          <button
            type="button"
            className={`delivery-destination-modal__type${
              destinationTab === 'sc' ? ' delivery-destination-modal__type--active' : ''
            }`}
            disabled={loading || pointsLoading}
            onClick={() => setDestinationTab('sc')}
          >
            Сортировочный центр (СЦ)
          </button>
          <button
            type="button"
            className={`delivery-destination-modal__type${
              destinationTab === 'pp' ? ' delivery-destination-modal__type--active' : ''
            }`}
            disabled={loading || pointsLoading}
            onClick={() => setDestinationTab('pp')}
          >
            ПВЗ (нужны короба)
          </button>
        </div>

        <p className="delivery-destination-modal__hint">
          {destinationTab === 'pp'
            ? 'Для ПВЗ укажите число транспортировочных коробов — на каждый QR свой стикер.'
            : 'Куда везёте груз: только СЦ WB, не обслуживаемый склад FBS. Пропуск и QR — на выбранный пункт.'}
          {' '}
          Москва и МО — {destinationTab === 'pp' ? ppPoints.length : scPoints.length}.
        </p>

        {destinationTab === 'pp' ? (
          <label className="delivery-destination-modal__field">
            <span>
              Число коробов (грузомест)
              {maxCargoBoxes != null ? ` · макс. ${maxCargoBoxes} по WB` : ''}
            </span>
            <input
              type="number"
              min={1}
              max={maxCargoBoxes ?? 1000}
              value={cargoBoxCount}
              disabled={loading || pointsLoading}
              onChange={(e) => {
                const next = parseInt(e.target.value, 10)
                setCargoBoxCount(Number.isFinite(next) && next > 0 ? next : 1)
              }}
            />
          </label>
        ) : null}

        <label className="delivery-destination-modal__field">
          <span>Поиск пункта отгрузки</span>
          <input
            type="search"
            value={searchQuery}
            disabled={loading || pointsLoading}
            placeholder="Город, название или адрес"
            onChange={(e) => setSearchQuery(e.target.value)}
          />
        </label>

        <div className="delivery-destination-modal__field">
          <span>
            {destinationTab === 'pp' ? 'ПВЗ' : 'СЦ отгрузки'}
            {visiblePoints.length !== points.length
              ? ` — найдено ${visiblePoints.length} из ${points.length}`
              : points.length > 0
                ? ` — ${points.length}`
                : ''}
          </span>
          <div
            className="delivery-destination-modal__points"
            role="listbox"
            aria-label={destinationTab === 'pp' ? 'ПВЗ' : 'СЦ отгрузки'}
          >
            {pointsLoading ? (
              <p className="delivery-destination-modal__points-empty">Загрузка пунктов…</p>
            ) : points.length === 0 ? (
              <p className="delivery-destination-modal__points-empty">
                {pointsPolling
                  ? 'Список подгружается в фоне…'
                  : destinationTab === 'pp'
                    ? '— нет ПВЗ в этом регионе —'
                    : '— нет СЦ в этом регионе —'}
              </p>
            ) : visiblePoints.length === 0 ? (
              <p className="delivery-destination-modal__points-empty">— ничего не найдено —</p>
            ) : (
              visiblePoints.map((point) => (
                <button
                  key={point.id}
                  type="button"
                  role="option"
                  aria-selected={selectedPointId === point.id}
                  className={`delivery-destination-modal__point${
                    selectedPointId === point.id
                      ? ' delivery-destination-modal__point--active'
                      : ''
                  }`}
                  disabled={loading}
                  onClick={() => setSelectedPointId(point.id)}
                >
                  {formatPointLabel(point)}
                </button>
              ))
            )}
          </div>
        </div>

        {selectedPoint ? (
          <p className="delivery-destination-modal__hint delivery-destination-modal__selected">
            Пропуск будет оформлен на: <strong>{formatPointLabel(selectedPoint)}</strong>
          </p>
        ) : null}

        <div className="delivery-destination-modal__field">
          <span>Дата отгрузки</span>
          <div className="delivery-destination-modal__dates">
            {dateLabels.map(({ offset, label }) => (
              <button
                key={offset}
                type="button"
                className={`btn btn--ghost delivery-destination-modal__date${
                  dateOffset === offset ? ' delivery-destination-modal__date--active' : ''
                }`}
                disabled={loading}
                onClick={() => setDateOffset(offset)}
              >
                {label}
                <small>{formatShippingDate(offset)}</small>
              </button>
            ))}
          </div>
        </div>

        {pointsError ? (
          <p className="delivery-destination-modal__error" role="alert">
            {pointsError}
          </p>
        ) : null}

        <div className="assembly-modal__actions">
          <button
            type="button"
            className="btn btn--ghost"
            disabled={loading || pointsLoading}
            onClick={() => void loadPoints({ refresh: true, preferredPointId: selectedPointId || saved.shippingPointId })}
          >
            Обновить список
          </button>
          <button
            type="button"
            className="btn btn--primary"
            disabled={loading || pointsLoading || selectedPointId === ''}
            onClick={handleConfirm}
          >
            {confirmLabel}
          </button>
          <button type="button" className="btn btn--secondary" onClick={onClose} disabled={loading}>
            Отмена
          </button>
        </div>
      </div>
    </div>
  )
}