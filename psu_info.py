"""
PSU energizada em cada boot, pelas leituras de PMBus que o verify imprime:

    [Info]    PSU 0 Input Voltage: 0.0 Volts
    [Info]    PSU 1 Input Voltage: 41.3 Volts
    [Info]    PSU 1 Output Power: 250.5 Watts

O log nao diz o tipo da fonte: AC ou DC sai da tensao de entrada (DC de -48 V
fica em 36-72 V, AC em 90-264 V). Uma PSU sem tensao na entrada pode estar
instalada (a FRU dela responde), mas nao alimenta a placa.

    from psu_info import ler, energizadas, resumo
    ler(linha, loop_psu)          # acumula em um dict por boot
    energizadas(loop_psu)         # [(slot, 'AC'|'DC', vin, pout), ...]
    resumo([psu de cada boot])    # ['PSU 1 (DC, Vin 41.0-41.6 V) em 67 de 67 boots']
"""

import re
from collections import Counter

PSU_RD_RE = re.compile(
    r'PSU (\d) (Input Voltage|Output Voltage|Output Current|Output Power):\s*(-?[\d.]+)')
CAMPO = {'Input Voltage': 'vin', 'Output Voltage': 'vout',
         'Output Current': 'iout', 'Output Power': 'pout'}
VIN_MIN = 10.0      # V: abaixo disso a PSU esta sem entrada
VIN_AC  = 80.0      # V: a partir disso a entrada e AC


def ler(linha, psu):
    """Guarda em psu[slot][campo] a primeira leitura do boot. True se a linha era de PSU."""
    m = PSU_RD_RE.search(linha)
    if not m:
        return False
    psu.setdefault(int(m.group(1)), {}).setdefault(CAMPO[m.group(2)], float(m.group(3)))
    return True


def tipo(vin):
    return 'AC' if vin >= VIN_AC else 'DC'


def energizadas(psu):
    """PSUs com tensao na entrada: [(slot, tipo, vin, pout)], por slot."""
    return [(s, tipo(d['vin']), d['vin'], d.get('pout'))
            for s, d in sorted(psu.items()) if d.get('vin', 0) >= VIN_MIN]


def chave(psu):
    """Configuracao do boot, ex. 'PSU 0 AC + PSU 1 DC' ('' sem leitura de PSU)."""
    if not psu:
        return ''
    on = energizadas(psu)
    return ' + '.join(f'PSU {s} {t}' for s, t, _, _ in on) or 'nenhuma PSU com entrada'


def resumo(psus):
    """Uma linha por configuracao encontrada, da mais frequente para a menos."""
    lidos = [p for p in psus if p]
    if not lidos:
        return []
    cont = Counter(chave(p) for p in lidos)
    linhas = []
    for k, n in cont.most_common():
        grupo = [p for p in lidos if chave(p) == k]
        partes = []
        for s in sorted({s for p in grupo for s, *_ in energizadas(p)}):
            vin = [d['vin'] for p in grupo for t, d in p.items() if t == s]
            t = tipo(min(vin))
            faixa = (f'{min(vin):.1f} V' if max(vin) - min(vin) < 0.05
                     else f'{min(vin):.1f}-{max(vin):.1f} V')
            partes.append(f'PSU {s} ({t}, Vin {faixa})')
        txt = ' + '.join(partes) or 'nenhuma PSU com entrada'
        linhas.append(f'{txt} em {n} de {len(lidos)} boots')
    return linhas
