from decimal import Decimal

def close_shift(opening_meter, closing_meter, rate, collected):
    opening, closing, price, cash = map(Decimal, map(str, (opening_meter, closing_meter, rate, collected)))
    if min(opening, closing, price, cash) < 0 or closing < opening:
        raise ValueError('invalid shift readings')
    volume = closing - opening
    expected = volume * price
    return {'volume': volume, 'expected': expected, 'variance': cash - expected}
