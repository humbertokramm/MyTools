"""Baixa os relatorios do MTS-5800-100G (PDF da Viavi) pelo SFTP.

O relatorio e gerado no proprio MTS -- botao "Create Report" ou o relatorio
automatico da aplicacao (Reports > Automatic Reports). Nao ha comando SCPI
para gerar relatorio nesta versao (bundle 26280): ele so existe na interface
(Bert_Ui). Cada relatorio fica em /user/disk/bert/reports como <nome>.pdf e
<nome>.cdm.json (os mesmos dados em JSON); o nome e o que o operador deu.

Este script lista e baixa esses arquivos, mantendo a data de criacao do MTS.
Do .cdm.json ele tira o tipo de teste e o transceptor (fabricante e serie)
da porta, para identificar de qual porta e cada relatorio.

Uso:
    py mts_relatorios.py                     lista os relatorios do MTS (nao baixa)
    py mts_relatorios.py baixar              baixa os que ainda nao estao na pasta
    py mts_relatorios.py --pasta DIR         o mesmo que "baixar --pasta DIR"
    py mts_relatorios.py baixar --desde "2026-12-09 10:00"
    py mts_relatorios.py baixar --nome RSLJO --pasta C:\\Testes\\VHW\\relatorios
    py mts_relatorios.py vigiar              fica baixando cada relatorio novo
                                             (use com o relatorio automatico)

Opcoes:
    --pasta DIR    destino (default: relatorios_mts na pasta atual)
    --desde DATA   so relatorios criados a partir de DATA (AAAA-MM-DD [HH:MM])
    --nome TEXTO   so relatorios cujo nome contem TEXTO
    --todos        baixa tambem o que nao e relatorio (RegisterDump, Plot_Data...)
    --ignora PREF  nao baixa relatorios cujo nome comeca com PREF (repetivel).
                   Default: GNSS -- o relatorio automatico sai tambem da
                   aplicacao GNSS. --com-gnss inclui esses.
Relatorio automatico (Reports > Automatic Reports): <app>_AutoReport<data>BASE.pdf,
so PDF, sem o .cdm.json; o texto do PDF traz os mesmos campos.
O relatorio pode estar em PDF (+ .cdm.json), Text, CSV, HTML ou XML.
    --intervalo S  segundos entre consultas no modo vigiar (default 30)
    --host/--user/--service   como no mts.py

Senha do SSH: Windows Credential Manager, servico "MTS-5800" (a mesma do mts.py).
"""
import argparse
import json
import os
import stat
import sys
import time
from datetime import datetime

import mts

PASTA_MTS = "/user/disk/bert/reports"
# formatos que o "Create Report" do MTS grava (PDF vem junto com o .cdm.json)
EXT_RELATORIO = (".pdf", ".cdm.json", ".txt", ".csv", ".html", ".xml")
# arquivos da mesma pasta que nao sao relatorio (so com --todos)
NAO_RELATORIO = ("RegisterDump", "Plot_Data")


def base_de(nome):
    """'RSLJO_0002.cdm.json' -> 'RSLJO_0002'."""
    for ext in (".cdm.json",) + EXT_RELATORIO[2:] + (".pdf", ".json"):
        if nome.lower().endswith(ext):
            return nome[:-len(ext)]
    return nome


def lista_remota(sf, todos=False):
    """{base: {'arquivos': [attr...], 'data': datetime}} da pasta de relatorios."""
    grupos = {}
    for a in sf.listdir_attr(PASTA_MTS):
        if not stat.S_ISREG(a.st_mode):
            continue
        n = a.filename
        if not todos and (not n.lower().endswith(EXT_RELATORIO)
                          or any(x in n for x in NAO_RELATORIO)):
            continue
        g = grupos.setdefault(base_de(n), {"arquivos": [], "data": None})
        g["arquivos"].append(a)
        d = datetime.fromtimestamp(a.st_mtime)
        g["data"] = max(g["data"], d) if g["data"] else d
    return grupos


def identifica(sf, base, grupo):
    """'Tipo de teste - transceptor' lido do .cdm.json (vazio sem o JSON)."""
    js = next((a for a in grupo["arquivos"] if a.filename.endswith(".cdm.json")), None)
    if js is None:
        return ""
    try:
        with sf.open(f"{PASTA_MTS}/{js.filename}", "rb") as f:
            d = json.loads(f.read().decode("utf-8", "replace"))
        partes = []
        for t in d.get("tests", []):
            cfg = t.get("configuration", {})
            con = next((v for k, v in cfg.items() if k.startswith("connector")
                        and isinstance(v, dict)), {})
            desc = t.get("type", "?")
            if con.get("vendor") or con.get("vendorSn"):
                desc += f" ({con.get('vendor', '').strip()} SN {con.get('vendorSn', '').strip()})"
            partes.append(desc)
        return "; ".join(partes)
    except Exception as e:
        return f"(JSON ilegivel: {type(e).__name__})"


def filtra(grupos, desde=None, nome=None, ignora=()):
    r = {}
    for b, g in grupos.items():
        if desde and g["data"] < desde:
            continue
        if nome and nome.lower() not in b.lower():
            continue
        if any(b.lower().startswith(i.lower()) for i in ignora):
            continue
        r[b] = g
    return dict(sorted(r.items(), key=lambda kv: kv[1]["data"]))


def ja_baixado(pasta, a):
    p = os.path.join(pasta, a.filename)
    return os.path.isfile(p) and os.path.getsize(p) == a.st_size


def baixa(sf, pasta, grupos):
    """Baixa o que falta. Devolve a lista de arquivos baixados."""
    os.makedirs(pasta, exist_ok=True)
    feitos = []
    for b, g in grupos.items():
        for a in sorted(g["arquivos"], key=lambda x: x.filename):
            if ja_baixado(pasta, a):
                continue
            destino = os.path.join(pasta, a.filename)
            parcial = destino + ".part"
            sf.get(f"{PASTA_MTS}/{a.filename}", parcial)
            if os.path.getsize(parcial) != a.st_size:
                os.remove(parcial)
                raise IOError(f"{a.filename}: tamanho diferente do MTS")
            os.replace(parcial, destino)
            os.utime(destino, (a.st_atime, a.st_mtime))      # data do MTS
            feitos.append(a.filename)
            print(f"  baixado: {a.filename}  ({a.st_size / 1024:.0f} KB)")
    return feitos


def mostra(sf, grupos):
    if not grupos:
        print("Nenhum relatorio.")
        return
    for b, g in grupos.items():
        tam = sum(a.st_size for a in g["arquivos"]) / 1024
        exts = ", ".join(sorted(a.filename[len(b):] for a in g["arquivos"]))
        print(f"{g['data']:%d/%m/%Y %H:%M}  {b}  [{exts}, {tam:.0f} KB]")
        info = identifica(sf, b, g)
        if info:
            print(f"                  {info}")


def data_arg(texto):
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d", "%d/%m/%Y %H:%M", "%d/%m/%Y"):
        try:
            return datetime.strptime(texto, fmt)
        except ValueError:
            pass
    raise argparse.ArgumentTypeError(f"data invalida: {texto} (use AAAA-MM-DD [HH:MM])")


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except AttributeError:
        pass
    ap = argparse.ArgumentParser(description="Relatorios do MTS-5800 pelo SFTP")
    ap.add_argument("acao", nargs="?", default=None, choices=["listar", "baixar", "vigiar"])
    ap.add_argument("--pasta", default=None)
    ap.add_argument("--desde", type=data_arg)
    ap.add_argument("--nome")
    ap.add_argument("--todos", action="store_true")
    ap.add_argument("--ignora", action="append", default=None,
                    help="prefixo de nome a ignorar (repetivel; default: GNSS)")
    ap.add_argument("--com-gnss", action="store_true",
                    help="inclui os relatorios da aplicacao GNSS")
    ap.add_argument("--intervalo", type=float, default=30)
    ap.add_argument("--host", default=mts.DEFAULT_HOST)
    ap.add_argument("--user", default=mts.DEFAULT_USER)
    ap.add_argument("--service", default=mts.DEFAULT_SERVICE)
    args = ap.parse_args()
    # sem acao: com --pasta quem chamou quer os arquivos; sem ela, so a lista
    if args.acao is None:
        args.acao = "baixar" if args.pasta else "listar"
    args.pasta = args.pasta or "relatorios_mts"
    # o relatorio automatico tambem sai da aplicacao GNSS, que nao e porta em teste
    if args.ignora is None:
        args.ignora = [] if args.com_gnss else ["GNSS"]

    if args.acao != "vigiar":
        mts.armar_watchdog(600)      # nunca fica pendurado se a rede travar

    cli = mts.conectar(args.host, args.user, args.service)
    try:
        sf = cli.open_sftp()
        sf.get_channel().settimeout(60)
        if args.acao == "listar":
            mostra(sf, filtra(lista_remota(sf, args.todos), args.desde, args.nome, args.ignora))
            print("\n(so listei, nada foi baixado. Para baixar: mts_relatorios.py baixar "
                  "[--pasta DIR] [--desde AAAA-MM-DD] [--nome TEXTO])")
        elif args.acao == "baixar":
            g = filtra(lista_remota(sf, args.todos), args.desde, args.nome, args.ignora)
            feitos = baixa(sf, args.pasta, g)
            print(f"{len(feitos)} arquivo(s) baixado(s) em {os.path.abspath(args.pasta)}"
                  + ("" if feitos else " (tudo ja estava la)"))
        else:
            # so o que aparecer daqui para frente (ou desde --desde)
            desde = args.desde or datetime.now().replace(second=0, microsecond=0)
            print(f"Vigiando {PASTA_MTS} a cada {args.intervalo:.0f} s; relatorios "
                  f"a partir de {desde:%d/%m %H:%M} vao para {os.path.abspath(args.pasta)}."
                  " Ctrl+C para parar.")
            while True:
                try:
                    g = filtra(lista_remota(sf, args.todos), desde, args.nome, args.ignora)
                    # o MTS ainda pode estar gravando o PDF: so baixa grupos
                    # sem mudanca ha pelo menos 15 s
                    limite = time.time() - 15
                    prontos = {b: x for b, x in g.items()
                               if all(a.st_mtime < limite for a in x["arquivos"])}
                    for b, x in prontos.items():
                        if not all(ja_baixado(args.pasta, a) for a in x["arquivos"]):
                            print(f"\n{datetime.now():%H:%M:%S} novo relatorio: {b}")
                            info = identifica(sf, b, x)
                            if info:
                                print(f"  {info}")
                            baixa(sf, args.pasta, {b: x})
                except (OSError, EOFError) as e:
                    print(f"\n{datetime.now():%H:%M:%S} conexao perdida ({e}); reconectando...")
                    cli.close()
                    time.sleep(args.intervalo)
                    cli = mts.conectar(args.host, args.user, args.service)
                    sf = cli.open_sftp()
                    sf.get_channel().settimeout(60)
                    continue
                time.sleep(args.intervalo)
    except KeyboardInterrupt:
        print("\nparado.")
    finally:
        cli.close()
        print("[ssh] fechado.")


if __name__ == "__main__":
    main()
