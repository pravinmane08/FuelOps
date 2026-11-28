from decimal import Decimal

def reconcile(opening, received, dispensed):
    values = tuple(Decimal(str(v)) for v in (opening, received, dispensed))
    if any(v < 0 for v in values):
        raise ValueError('negative quantity')
    closing = values[0] + values[1] - values[2]
    if closing < 0:
        raise ValueError('negative stock')
    return closing
