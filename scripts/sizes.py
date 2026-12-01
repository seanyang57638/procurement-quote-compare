"""Compare physical dimensions and chart-specific size labels without guessing conversions."""
from decimal import Decimal, InvalidOperation
from unicodedata import normalize

MM = {"mm": Decimal(1), "cm": Decimal(10), "m": Decimal(1000),
      "毫米": Decimal(1), "厘米": Decimal(10), "米": Decimal(1000)}


def token(value):
    return normalize("NFKC", str(value if value is not None else "")).strip().upper()


def millimetres(spec, key, zero=False):
    try:
        val = Decimal(str(spec[key])) * MM[str(spec["unit"]).strip().lower()]
        if val.is_finite() and (val >= 0 if zero else val > 0):
            return val
    except (KeyError, InvalidOperation, TypeError):
        pass
    return None


def axes(size):
    kind, basis = size.get("type"), size.get("basis")
    if kind == "纸箱":
        if basis not in ("内径", "外径"):
            return None
        dims = [millimetres(size, axis) for axis in ("length", "width", "height")]
        return (basis, dims) if None not in dims else None
    if kind == "快递袋":
        if basis not in ("可用长", "含舌总长"):
            return None
        width, length = (millimetres(size, axis) for axis in ("width", "length"))
        flap = millimetres(size, "flap", zero=True)
        if None in (width, length, flap):
            return None
        usable = length - flap if basis == "含舌总长" else length
        return ("可用长", [width, usable, flap]) if usable > 0 else None
    return None


def size_issue(need, offer):
    if not need:
        return None
    if not isinstance(need, dict) or not isinstance(offer, dict) or need.get("type") != offer.get("type"):
        return "请补报与买方同品类的完整尺寸或尺码。"
    kind = need.get("type")
    if kind in ("纸箱","快递袋"):
        a, b = axes(need), axes(offer)
        if a is None or b is None:
            return "请注明尺寸单位、测量口径及所有必要尺寸。"
        if a[0] != b[0]:
            return f"采购要求{a[0]}，供应商报{b[0]}。请补报{a[0]}长、宽、高。"
        try:
            tolerance = Decimal(str(need.get("tolerance_mm", 0)))
            if not tolerance.is_finite() or tolerance < 0:
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            return "请采购方确认允许的尺寸公差（毫米）。"
        labels = ("长","宽","高") if kind == "纸箱" else ("袋宽","可用长","封舌")
        differences = [f"{label}需 {x:f} mm，实报 {y:f} mm" for label,x,y in zip(labels,a[1],b[1])
                       if abs(x-y) > tolerance]
        if differences:
            return "。".join(differences) + f"。请确认能否按采购尺寸供货，允许公差 {tolerance:f} mm。"
        return None
    if kind in ("服装","鞋码"):
        if not token(need.get("chart")) or token(need.get("chart")) != token(offer.get("chart")):
            return f"采购使用 {need.get('chart') or '待补'} 尺码表，供应商使用 {offer.get('chart') or '待补'}。请核对版型和尺码表。"
        if kind == "鞋码" and (not token(need.get("system")) or token(need.get("system")) != token(offer.get("system"))):
            return f"要求 {need.get('system')} {need.get('label')}，实报 {offer.get('system') or '待补'} {offer.get('label') or '待补'}。请提供同表换码依据。"
        aliases = need.get("aliases") or []
        if not isinstance(aliases,list) or not token(need.get("label")):
            return "请确认采购尺码及同表内认可的别名。"
        accepted = {token(x) for x in [need["label"],*aliases] if token(x)}
        if token(offer.get("label")) not in accepted:
            return "所报尺码与采购要求不同，请核实对应尺码。"
        return None
    return "此类尺寸还需确认测量口径。"


def display_size(size):
    if not isinstance(size, dict):
        return ""
    get = lambda k: str(size[k]) if size.get(k) is not None else "?"
    kind = size.get("type")
    if kind == "纸箱":
        return f"{get('basis')} {get('length')}×{get('width')}×{get('height')} {get('unit')}"
    if kind == "快递袋":
        return f"宽 {get('width')} / {get('basis')} {get('length')} / 舌 {get('flap')} {get('unit')}"
    if kind in ("服装","鞋码"):
        return " ".join(str(x) for x in (size.get("chart"), size.get("system"), size.get("label")) if x)
    return str(kind or "")
