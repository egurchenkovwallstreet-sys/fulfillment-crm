"""Населённые пункты в радиусе ~50 км от МКАД — запросы и фильтр WB shipping-points."""


def _dedupe_cities(cities: tuple[str, ...]) -> tuple[str, ...]:
  seen: set[str] = set()
  ordered: list[str] = []
  for city in cities:
    key = city.strip().lower().replace("ё", "е")
    if not key or key in seen:
      continue
    seen.add(key)
    ordered.append(city.strip())
  return tuple(ordered)


def _normalize_haystack(value: object) -> str:
  return str(value or "").strip().lower().replace("ё", "е")


# WB API: только city — обходим ближний пояс МКАД (без «Московская область» целиком).
# Быстрый ответ в HTTP, пока полный кэш строится в Celery (~1 мин).
MKAD_BOOTSTRAP_QUERY_CITIES: tuple[str, ...] = (
  "Москва",
  "Химки",
  "Мытищи",
  "Вёшки",
  "Люберцы",
  "Балашиха",
  "Подольск",
  "Котельники",
)

MKAD_50KM_QUERY_CITIES: tuple[str, ...] = _dedupe_cities((
  "Москва",
  "Химки",
  "Долгопрудный",
  "Лобня",
  "Мытищи",
  "Королёв",
  "Пушкино",
  "Щёлково",
  "Ивантеевка",
  "Фрязино",
  "Реутов",
  "Балашиха",
  "Люберцы",
  "Котельники",
  "Дзержинский",
  "Лыткарино",
  "Томилино",
  "Раменское",
  "Жуковский",
  "Ногинск",
  "Электросталь",
  "Красногорск",
  "Одинцово",
  "Краснознаменск",
  "Голицыно",
  "Видное",
  "Домодедово",
  "Подольск",
  "Климовск",
  "Апрелевка",
  "Троицк",
  "Щербинка",
  "Московский",
  "Коммунарка",
  "Внуково",
  "Коледино",
  "Софьино",
  "Лосино-Петровский",
  "Дедовск",
  "Путилково",
  "Рассказовка",
  "Бронницы",
  "Малаховка",
  "Сходня",
  "Вёшки",
  "Вешки",
  "Липкинское",
  "Электроугли",
  "Белые Столбы",
))

# Известные СЦ фулфилмента — допуск по названию, если WB вернул «чужой» city.
MKAD_SC_NAME_HINTS: tuple[str, ...] = (
  "кавказск",
  "кавказский бульвар",
  "белая дача",
  "белые столбы",
  "вешк",
  "липкин",
  "софьино",
  "коледино",
  "внуков",
  "подольск",
)

# Обратная совместимость импортов.
MOSCOW_REGION_50KM_CITIES = MKAD_50KM_QUERY_CITIES

MKAD_MATCH_TOKENS: tuple[str, ...] = tuple(
  sorted({_normalize_haystack(city) for city in MKAD_50KM_QUERY_CITIES})
)

# Пункты дальше ~50 км от МКАД / другие регионы — отбрасываем после ответа WB.
MKAD_OUTSIDE_TOKENS: tuple[str, ...] = (
  "серпухов",
  "ступино",
  "кашира",
  "егорьевск",
  "воскресенск",
  "дмитров",
  "дубна",
  "волоколамск",
  "можайск",
  "сергиев посад",
  "сергиев",
  "наро-фоминск",
  "орехово-зуев",
  "клин",
  "истра",
  "чехов",
  "ячрома",
  "коломна",
  "павловский посад",
  "электрогорск",
  "шатура",
  "руза",
  "звенигород",
  "тула",
  "рязань",
  "тверь",
  "ярославль",
  "владимир",
  "калуга",
  "воронеж",
  "нижний новгород",
  "санкт-петербург",
  "спб",
  "краснодар",
  "екатеринбург",
  "новосибирск",
  "самара",
  "ростов",
  "казань",
  "уфа",
  "пермь",
  "красноярск",
  "белгород",
  "тамбов",
  "пенза",
  "саратов",
  "челябинск",
  "омск",
)


def _token_in_haystack(haystack: str, token: str) -> bool:
  """Слово целиком — не «грузовой» из-за «руз» и т.п."""
  if not token or not haystack:
    return False
  padded = f" {haystack} "
  needle = f" {token} "
  if needle in padded:
    return True
  if haystack.startswith(f"{token} ") or haystack.endswith(f" {token}"):
    return True
  if haystack == token:
    return True
  return False


def point_within_mkad_50km(point: dict) -> bool:
  """Пункт из WB попадает в зону отгрузки фулфилмента (МКАД + 50 км)."""
  if not isinstance(point, dict):
    return False
  haystack = " ".join(
    _normalize_haystack(point.get(key))
    for key in ("city", "address", "name")
  )
  if not haystack:
    return False
  for token in MKAD_OUTSIDE_TOKENS:
    if _token_in_haystack(haystack, token):
      return False

  office = _normalize_haystack(point.get("officeType"))
  if office in ("sc", "pp", "pvz", "ppl"):
    if any(hint in haystack for hint in MKAD_SC_NAME_HINTS):
      return True
    # Ответ WB по city уже привязан к городу запроса — не режем нестандартные названия.
    if office == "sc":
      return True
    for token in MKAD_MATCH_TOKENS:
      if token and token in haystack:
        return True
    if "москов" in haystack:
      return True

  if (
    haystack.startswith("москва")
    or ", москва" in f" {haystack} "
    or " г. москва" in haystack
    or haystack == "москва"
  ):
    return True
  if "зеленоград" in haystack:
    return True
  for token in MKAD_MATCH_TOKENS:
    if token and token in haystack:
      return True
  return False