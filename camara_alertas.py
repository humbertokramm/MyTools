#!/usr/bin/env python3
"""
Alerta da câmara climática por e-mail, rodando no PC do usuário.

O PC da câmara não tem saída para a internet; este serviço roda num PC que
enxerga a rede do laboratório e tem e-mail. A cada minuto ele lê as leituras
novas do monitor (http://172.22.239.100/api/camara.csv) e aplica duas regras:

  Temperatura alta  PV mais de LIMIAR_C acima do SP por MINUTOS minutos
                    seguidos, com o perfil fora de OFF. Um e-mail por episódio;
                    avisa "normalizou" quando o PV volta para perto do SP
                    (|PV-SP| <= LIMIAR_C) e fica assim por REARME_MIN minutos.
  Evento desligou   CHAMBER, HUMIDITY ou DRY AIR PURGE passou de ON para OFF
                    sem o perfil ter ido para OFF (parar o perfil é normal).
                    Avisa de novo quando o evento volta.

O serviço fica sempre rodando; os e-mails só saem com as notificações ligadas
na página http://127.0.0.1:8790 (só acessível deste PC). Desligado, ele segue
registrando o que teria avisado.

Arquivos em %LOCALAPPDATA%\\camara_alertas:
  estado.json   ligado/desligado, destinatários, alerta de temperatura ativo
  alertas.log   leituras com problema, alertas, envios e mudanças na página
  config.json   opcional, servidor de e-mail (lido a cada envio). Padrão:
      {"smtp_host": "datacom-com-br.mail.protection.outlook.com",
       "smtp_porta": 25, "starttls": true, "remetente": ""}
      remetente vazio = o primeiro destinatário.

Uso:  pythonw camara_alertas.py      (sem janela; a página mostra tudo)
      python camara_alertas.py       (com console, para depuração)
Só biblioteca padrão, Python 3.6+.
"""

import csv
import io
import json
import os
import re
import smtplib
import ssl
import sys
import threading
import time
import urllib.request
from collections import deque
from datetime import datetime
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn

URL_MONITOR = "http://172.22.239.100"
PORTA = 8790
INTERVALO = 60              # s entre consultas ao monitor
ATRASO_COLETA = 15          # s depois da virada do minuto (o monitor grava no minuto cheio)
LIMIAR_C = 5.0              # °C acima do setpoint
MINUTOS = 15                # tempo seguido acima do limite até avisar
REARME_MIN = 30             # tempo de volta ao normal até avisar "normalizou"
MAX_BURACO = 5 * 60         # leituras mais espaçadas que isso recomeçam a contagem de tempo
JANELA_INICIAL = (MINUTOS + 5) * 60   # leituras lidas ao iniciar, para retomar o estado
SEM_DADOS_MIN = 5           # sem leitura nova por mais que isso: aviso na página
TIMEOUT_HTTP = 20
EVENTOS = (("ev_chamber", "CHAMBER"), ("ev_humidity", "HUMIDITY"),
           ("ev_purge", "DRY AIR PURGE"))

CONFIG_PADRAO = {
    "smtp_host": "datacom-com-br.mail.protection.outlook.com",
    "smtp_porta": 25,
    "starttls": True,
    "remetente": "",
    "timeout": 20,
}

PASTA = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "camara_alertas")
ARQ_ESTADO = os.path.join(PASTA, "estado.json")
ARQ_LOG = os.path.join(PASTA, "alertas.log")
ARQ_CONFIG = os.path.join(PASTA, "config.json")

_EMAIL_RE = re.compile(r"^[a-z0-9._%+\-]+@([a-z0-9\-]+\.)+[a-z]{2,}$")
_log_lock = threading.Lock()


def log(texto):
    linha = "%s  %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), texto)
    with _log_lock:
        try:
            with open(ARQ_LOG, "a", encoding="utf-8") as f:
                f.write(linha + "\n")
        except OSError:
            pass
    if sys.stdout is not None:
        try:
            print(linha, flush=True)
        except Exception:
            pass


def _num(v, sinal=False):
    if v is None:
        return "—"
    return (("%+.1f" if sinal else "%.1f") % v).replace(".", ",")


def _hora(ts):
    return datetime.fromtimestamp(ts).strftime("%d/%m/%Y %H:%M")


# ------------------------------------------------------------ regras

def regras_texto():
    lim = _num(LIMIAR_C)
    return [
        "Temperatura alta: PV mais de %s °C acima do setpoint por %d min seguidos, "
        "com o perfil fora de OFF. Avisa de novo quando o PV fica %d min a até %s °C do setpoint."
        % (lim, MINUTOS, REARME_MIN, lim),
        "Evento desligou: CHAMBER, HUMIDITY ou DRY AIR PURGE passou de ON para OFF sem o "
        "perfil ter ido para OFF. Avisa de novo quando o evento volta.",
    ]


def _situacao(d):
    evs = " · ".join("%s %s" % (nome, "—" if d.get(col) is None else ("ON" if d[col] else "OFF"))
                     for col, nome in EVENTOS)
    step = d.get("step")
    alarmes = d.get("alarmes") or "nenhum"
    if all(d.get(col) is None for col, _ in EVENTOS):
        alarmes = "não lido"            # leitura anterior à gravação de eventos e alarmes
    return ("Temperatura medida (PV): %s °C\n"
            "Setpoint (SP):           %s °C\n"
            "Perfil:   %s · %s · step %s\n"
            "Eventos:  %s\n"
            "Alarmes do controlador: %s\n"
            "Leitura de %s"
            % (_num(d.get("t_pv")), _num(d.get("t_sp")), d.get("perfil") or "?",
               d.get("estado") or "?", "?" if step is None else step, evs,
               alarmes, _hora(d["ts"])))


def _link(de, ate):
    return "%s/camara#de=%d&ate=%d" % (URL_MONITOR, de, ate)


def _alerta(tipo, d, texto, assunto, abertura, de_grafico):
    corpo = ("%s\n\n%s\n\nGráfico: %s\n\nRegras deste alerta:\n- %s\n\n"
             "Enviado pelo camara_alertas.py (notificações em http://127.0.0.1:%d no PC que roda o serviço).\n"
             % (abertura, _situacao(d), _link(de_grafico, d["ts"] + 3 * 3600),
                "\n- ".join(regras_texto()), PORTA))
    return {"tipo": tipo, "ts": d["ts"], "texto": texto,
            "assunto": "[Câmara climática] " + assunto, "corpo": corpo}


class Regras(object):
    """Aplica as regras leitura a leitura. Não faz rede nem arquivo: dá para
    testar com leituras sintéticas ou com o histórico."""

    def __init__(self, em_alerta=False, ev_alertados=()):
        self.ant = None                  # leitura anterior
        self.fora_desde = None           # PV acima do limite desde (ts)
        self.normal_desde = None         # PV de volta perto do SP desde (ts), com alerta ativo
        self.em_alerta = bool(em_alerta)
        self.ev_alertados = set(ev_alertados)   # eventos que desligaram e ainda não voltaram

    def processar(self, d, avisar_eventos=True):
        """d: dict com ts, t_pv, t_sp, perfil, estado, step, ev_*, alarmes.
        Devolve a lista de alertas (dicts) gerados por esta leitura."""
        alertas = []
        ts, est = d["ts"], d.get("estado") or ""
        ant, self.ant = self.ant, d
        if ant is not None and ts - ant["ts"] > MAX_BURACO:
            self.fora_desde = self.normal_desde = None     # sem leituras: recomeça a contar

        # ---- eventos (comparados mesmo depois de um buraco: desligar no meio dele é notícia)
        if ant is not None:
            desligou = [n for c, n in EVENTOS if ant.get(c) == 1 and d.get(c) == 0]
            voltou = [n for c, n in EVENTOS if ant.get(c) == 0 and d.get(c) == 1]
            if desligou and est != "OFF":
                self.ev_alertados.update(desligou)
                if avisar_eventos:
                    nomes = " e ".join(desligou)
                    verbo = "desligaram" if len(desligou) > 1 else "desligou"
                    alertas.append(_alerta(
                        "evento", d, "%s %s (perfil %s)" % (nomes, verbo, est or "?"),
                        "ALERTA: %s %s" % (nomes, verbo),
                        "%s da câmara climática %s às %s, com o perfil em %s."
                        % (nomes, verbo, datetime.fromtimestamp(ts).strftime("%H:%M"), est or "?"),
                        ts - 3600))
            voltou = [n for n in voltou if n in self.ev_alertados]
            if voltou:
                self.ev_alertados.difference_update(voltou)
                if avisar_eventos:
                    nomes = " e ".join(voltou)
                    verbo = "ligaram" if len(voltou) > 1 else "ligou"
                    alertas.append(_alerta(
                        "evento_ok", d, "%s %s de novo" % (nomes, verbo),
                        "%s %s de novo" % (nomes, verbo),
                        "%s da câmara climática %s de novo às %s."
                        % (nomes, verbo, datetime.fromtimestamp(ts).strftime("%H:%M")),
                        ts - 3 * 3600))
        if est == "OFF":
            self.ev_alertados.clear()    # perfil parado: o que estava desligado deixa de importar

        # ---- temperatura
        pv, sp = d.get("t_pv"), d.get("t_sp")
        if pv is None or sp is None:
            return alertas
        dif = pv - sp
        if est != "OFF" and dif > LIMIAR_C:
            self.normal_desde = None
            if self.fora_desde is None:
                self.fora_desde = ts
            if not self.em_alerta and ts - self.fora_desde >= MINUTOS * 60:
                self.em_alerta = True
                minutos = int(round((ts - self.fora_desde) / 60.0))
                alertas.append(_alerta(
                    "temperatura", d,
                    "PV %s °C, SP %s °C (%s °C há %d min)" % (_num(pv), _num(sp), _num(dif, True), minutos),
                    "ALERTA: temperatura %s °C, setpoint %s °C" % (_num(pv), _num(sp)),
                    "A câmara climática está há %d min com a temperatura %s °C acima do setpoint "
                    "(desde %s)." % (minutos, _num(dif), _hora(self.fora_desde)),
                    self.fora_desde - 3600))
        else:
            self.fora_desde = None
            if self.em_alerta and est != "OFF" and abs(dif) <= LIMIAR_C:
                if self.normal_desde is None:
                    self.normal_desde = ts
                if ts - self.normal_desde >= REARME_MIN * 60:
                    self.em_alerta = False
                    self.normal_desde = None
                    alertas.append(_alerta(
                        "temperatura_ok", d,
                        "temperatura normalizou (PV %s °C, SP %s °C)" % (_num(pv), _num(sp)),
                        "temperatura normalizou (%s °C)" % _num(pv),
                        "A temperatura da câmara climática voltou para perto do setpoint "
                        "e ficou assim por %d min." % REARME_MIN,
                        ts - 6 * 3600))
            else:
                self.normal_desde = None
        return alertas


# ------------------------------------------------------------ monitor

_CSV_CAMPOS = {"epoch": "ts", "temp_pv": "t_pv", "temp_sp": "t_sp", "umid_pv": "h_pv",
               "umid_sp": "h_sp", "produto_pv": "p_pv", "produto_sp": "p_sp",
               "perfil": "perfil", "estado": "estado", "step": "step",
               "chamber": "ev_chamber", "humidity": "ev_humidity",
               "dry_air_purge": "ev_purge", "alarmes": "alarmes"}
_CSV_NUM = {"t_pv": float, "t_sp": float, "h_pv": float, "h_sp": float, "p_pv": float,
            "p_sp": float, "ts": int, "step": int, "ev_chamber": int, "ev_humidity": int,
            "ev_purge": int}


def ler_monitor(de, ate):
    """Leituras do monitor entre de e ate (epoch), em ordem."""
    url = "%s/api/camara.csv?de=%d&ate=%d" % (URL_MONITOR, de, ate)
    with urllib.request.urlopen(url, timeout=TIMEOUT_HTTP) as r:
        texto = r.read().decode("utf-8")
    saida = []
    for linha in csv.DictReader(io.StringIO(texto)):
        d = {}
        for campo, chave in _CSV_CAMPOS.items():
            v = linha.get(campo, "")
            if chave in _CSV_NUM:
                try:
                    v = _CSV_NUM[chave](v) if v != "" else None
                except ValueError:
                    v = None
            d[chave] = v
        if d["ts"] is not None:
            saida.append(d)
    return saida


# ------------------------------------------------------------ e-mail

def config():
    c = dict(CONFIG_PADRAO)
    try:
        with open(ARQ_CONFIG, encoding="utf-8") as f:
            c.update(json.load(f))
    except OSError:
        pass
    except ValueError as e:
        raise RuntimeError("config.json inválido: %s" % e)
    return c


def enviar_email(destinos, assunto, corpo):
    c = config()
    remetente = c.get("remetente") or destinos[0]
    msg = EmailMessage()
    msg["Subject"] = assunto
    msg["From"] = "Câmara climática <%s>" % remetente
    msg["To"] = ", ".join(destinos)
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=remetente.split("@")[-1])
    msg.set_content(corpo)
    with smtplib.SMTP(c["smtp_host"], int(c["smtp_porta"]), timeout=int(c["timeout"])) as s:
        s.ehlo()
        if c.get("starttls"):
            s.starttls(context=ssl.create_default_context())
            s.ehlo()
        s.send_message(msg, from_addr=remetente, to_addrs=list(destinos))


# ------------------------------------------------------------ serviço

class Servico(object):
    def __init__(self):
        self.lock = threading.Lock()
        self.cfg = self._carregar()
        self.regras = None
        self.ultima = None               # última leitura recebida
        self.coleta = {"ok": None, "erro": "", "quando": 0}
        self.historico = deque(maxlen=50)
        self.envio = {"ok": None, "erro": "", "quando": 0, "tipo": ""}
        self.ultimo_teste = 0

    # ---- estado persistente
    def _carregar(self):
        try:
            with open(ARQ_ESTADO, encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            d = {}
        d.setdefault("ligado", False)
        d.setdefault("destinos", [])
        d.setdefault("em_alerta", False)
        d.setdefault("ev_alertados", [])
        return d

    def _salvar(self):
        tmp = ARQ_ESTADO + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, ARQ_ESTADO)

    # ---- coleta
    def ciclo(self):
        agora = int(time.time())
        with self.lock:
            ultimo_ts = self.ultima["ts"] if self.ultima else None
        inicial = ultimo_ts is None or agora - ultimo_ts > JANELA_INICIAL
        de = agora - JANELA_INICIAL if inicial else ultimo_ts + 1
        try:
            leituras = ler_monitor(de, agora)
        except Exception as e:
            erro = "%s: %s" % (type(e).__name__, e)
            with self.lock:
                novo = self.coleta["ok"] is not False or self.coleta["erro"] != erro
                self.coleta = {"ok": False, "erro": erro, "quando": agora}
            if novo:
                log("MONITOR   sem resposta: %s" % erro)
            return
        with self.lock:
            if self.coleta["ok"] is False:
                log("MONITOR   respondendo de novo")
            self.coleta = {"ok": True, "erro": "", "quando": agora}
            if inicial:
                # começo (ou volta depois de o PC dormir): retoma o estado pelas últimas
                # leituras sem avisar de eventos antigos
                velha = self.regras
                self.regras = Regras(velha.em_alerta if velha else self.cfg["em_alerta"],
                                     velha.ev_alertados if velha else self.cfg["ev_alertados"])
            alertas = []
            for d in leituras:
                for a in self.regras.processar(d, avisar_eventos=not inicial):
                    if not inicial or agora - a["ts"] <= MAX_BURACO:
                        alertas.append(a)
                self.ultima = d
            mudou = (self.regras.em_alerta != self.cfg["em_alerta"]
                     or sorted(self.regras.ev_alertados) != sorted(self.cfg["ev_alertados"]))
            if mudou:
                self.cfg["em_alerta"] = self.regras.em_alerta
                self.cfg["ev_alertados"] = sorted(self.regras.ev_alertados)
                self._salvar()
        for a in alertas:
            self.notificar(a)

    def notificar(self, a):
        with self.lock:
            ligado, destinos = self.cfg["ligado"], list(self.cfg["destinos"])
            item = {"ts": a["ts"], "tipo": a["tipo"], "texto": a["texto"], "email": ""}
            self.historico.appendleft(item)
        if not ligado:
            item["email"] = "notificações desligadas"
        elif not destinos:
            item["email"] = "sem destinatários"
        if item["email"]:
            log("ALERTA    %s  (%s, nenhum e-mail)" % (a["texto"], item["email"]))
            return
        item["email"] = "enviando…"
        log("ALERTA    %s" % a["texto"])
        threading.Thread(target=self._enviar, args=(a, destinos, item),
                         name="email", daemon=True).start()

    def _enviar(self, a, destinos, item):
        try:
            enviar_email(destinos, a["assunto"], a["corpo"])
            erro = ""
        except Exception as e:
            erro = "%s: %s" % (type(e).__name__, e)
        with self.lock:
            self.envio = {"ok": not erro, "erro": erro, "quando": int(time.time()), "tipo": a["tipo"]}
            item["email"] = ("falhou: " + erro) if erro else "enviado para %d" % len(destinos)
        log("%s  %s para %s%s" % ("ENVIADO " if not erro else "FALHOU  ", a["tipo"],
                                  ", ".join(destinos), (": " + erro) if erro else ""))

    def laco(self):
        while True:
            try:
                self.ciclo()
            except Exception as e:      # o laço nunca morre
                log("ERRO      %s: %s" % (type(e).__name__, e))
            espera = INTERVALO - (time.time() - ATRASO_COLETA) % INTERVALO
            time.sleep(max(1.0, espera))

    # ---- ações da página
    def ligar(self, ligado):
        with self.lock:
            if ligado and not self.cfg["destinos"]:
                raise ValueError("Adicione pelo menos um e-mail antes de ligar.")
            self.cfg["ligado"] = bool(ligado)
            self._salvar()
        log("PÁGINA    notificações %s" % ("LIGADAS" if ligado else "desligadas"))

    def destino(self, acao, email):
        e = (email or "").strip().lower()
        if not _EMAIL_RE.match(e):
            raise ValueError("E-mail inválido.")
        with self.lock:
            lista = self.cfg["destinos"]
            if acao == "adicionar":
                if e in lista:
                    return "Este e-mail já está na lista."
                lista.append(e)
            else:
                if e not in lista:
                    return "Este e-mail não está na lista."
                lista.remove(e)
                if not lista and self.cfg["ligado"]:
                    self.cfg["ligado"] = False
            self._salvar()
        log("PÁGINA    %s %s" % ("adicionado" if acao == "adicionar" else "removido", e))
        return "Adicionado." if acao == "adicionar" else "Removido."

    def teste(self):
        with self.lock:
            destinos = list(self.cfg["destinos"])
            if not destinos:
                raise ValueError("Adicione pelo menos um e-mail.")
            if time.time() - self.ultimo_teste < 30:
                raise ValueError("Aguarde meio minuto entre os testes.")
            self.ultimo_teste = time.time()
            d = dict(self.ultima) if self.ultima else None
        corpo = ("E-mail de teste do alerta da câmara climática.\n\n"
                 "Se chegou, os alertas vão chegar neste endereço (confira também o lixo eletrônico).\n\n"
                 "Regras:\n- %s\n\n%s\n"
                 % ("\n- ".join(regras_texto()),
                    ("Situação agora:\n" + _situacao(d)) if d else "Ainda sem leitura do monitor."))
        try:
            enviar_email(destinos, "[Câmara climática] E-mail de teste do alerta", corpo)
            erro = ""
        except Exception as e:
            erro = "%s: %s" % (type(e).__name__, e)
        with self.lock:
            self.envio = {"ok": not erro, "erro": erro, "quando": int(time.time()), "tipo": "teste"}
        log("%s  teste para %s%s" % ("ENVIADO " if not erro else "FALHOU  ", ", ".join(destinos),
                                     (": " + erro) if erro else ""))
        return erro, destinos

    def status(self):
        with self.lock:
            agora = int(time.time())
            r = self.regras
            try:
                c = config()
                servidor = "%s:%s%s" % (c["smtp_host"], c["smtp_porta"], " (STARTTLS)" if c.get("starttls") else "")
                remetente = c.get("remetente") or "(o primeiro destinatário)"
            except RuntimeError as e:
                servidor, remetente = str(e), "?"
            return {"agora": agora,
                    "ligado": self.cfg["ligado"],
                    "destinos": list(self.cfg["destinos"]),
                    "regras": regras_texto(),
                    "ultima": self.ultima,
                    "sem_dados_min": SEM_DADOS_MIN,
                    "coleta": dict(self.coleta),
                    "temperatura": {"em_alerta": r.em_alerta if r else self.cfg["em_alerta"],
                                    "fora_desde": r.fora_desde if r else None,
                                    "normal_desde": r.normal_desde if r else None,
                                    "limiar": LIMIAR_C, "minutos": MINUTOS},
                    "ev_alertados": sorted(r.ev_alertados) if r else self.cfg["ev_alertados"],
                    "historico": list(self.historico),
                    "envio": dict(self.envio),
                    "servidor": servidor, "remetente": remetente,
                    "pasta": PASTA, "monitor": URL_MONITOR}


SERVICO = None


class Pagina(BaseHTTPRequestHandler):
    def log_message(self, *args):        # pythonw não tem stderr
        pass

    def _local(self):
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost")

    def _responder(self, corpo, tipo, status=200):
        self.send_response(status)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(corpo)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(corpo)

    def _json(self, obj, status=200):
        self._responder(json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                        "application/json; charset=utf-8", status)

    def do_GET(self):
        if not self._local():
            return self._responder(b"", "text/plain", 403)
        caminho = self.path.split("?")[0]
        if caminho == "/":
            self._responder(PAGINA.encode("utf-8"), "text/html; charset=utf-8")
        elif caminho == "/api/estado":
            self._json(SERVICO.status())
        else:
            self._responder(b"not found", "text/plain", 404)

    def do_POST(self):
        # Content-Type JSON obriga o navegador a pedir permissão (CORS) antes: outra página
        # aberta no navegador não consegue mexer aqui.
        if not self._local() or not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return self._responder(b"", "text/plain", 403)
        try:
            tam = min(int(self.headers.get("Content-Length", 0)), 4096)
            dados = json.loads(self.rfile.read(tam).decode("utf-8") or "{}")
            if self.path == "/api/ligar":
                SERVICO.ligar(bool(dados.get("ligado")))
                self._json({"ok": True, "msg": "Notificações %s." % ("ligadas" if dados.get("ligado") else "desligadas")})
            elif self.path in ("/api/destinos/adicionar", "/api/destinos/remover"):
                self._json({"ok": True, "msg": SERVICO.destino(self.path.rsplit("/", 1)[1], dados.get("email"))})
            elif self.path == "/api/teste":
                erro, destinos = SERVICO.teste()
                if erro:
                    self._json({"ok": False, "msg": "O e-mail de teste não saiu: " + erro}, 502)
                else:
                    self._json({"ok": True, "msg": "E-mail de teste enviado para %s. Confira a caixa de "
                                                   "entrada e o lixo eletrônico." % ", ".join(destinos)})
            else:
                self._responder(b"not found", "text/plain", 404)
        except ValueError as e:
            self._json({"ok": False, "msg": str(e)}, 400)


class Servidor(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = False          # no Windows, reuse deixaria rodar duas cópias na mesma porta


def main():
    global SERVICO
    os.makedirs(PASTA, exist_ok=True)
    try:
        httpd = Servidor(("127.0.0.1", PORTA), Pagina)
    except OSError as e:
        log("INÍCIO    porta %d ocupada (já está rodando?): %s" % (PORTA, e))
        sys.exit(1)
    SERVICO = Servico()
    log("INÍCIO    http://127.0.0.1:%d  notificações %s, %d destinatário(s)"
        % (PORTA, "LIGADAS" if SERVICO.cfg["ligado"] else "desligadas", len(SERVICO.cfg["destinos"])))
    threading.Thread(target=SERVICO.laco, name="coleta", daemon=True).start()
    httpd.serve_forever()


# ------------------------------------------------------------ página

PAGINA = r"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Alerta da câmara</title>
<style>
  :root { color-scheme: light dark;
    --fundo: #f4f6f8; --cartao: #fff; --tinta: #1c2733; --tinta2: #5a6b7b;
    --borda: #e4e9ee; --campo: #b8c4cf; --link: #2a78d6; --alerta: #c93c37; --ok: #1a7f37;
    --ligado: #1a7f37; --desligado: #8a97a3; }
  @media (prefers-color-scheme: dark) { :root {
    --fundo: #14191f; --cartao: #1d242c; --tinta: #dbe4ec; --tinta2: #8a97a3;
    --borda: #2a333d; --campo: #3a4653; --link: #3987e5; --alerta: #e66767; --ok: #4fbf6a;
    --ligado: #2f9e4f; --desligado: #4a5562; } }
  * { box-sizing: border-box; }
  body { font-family: "Segoe UI", Arial, sans-serif; margin: 0; padding: 1.5rem 1rem;
         background: var(--fundo); color: var(--tinta); }
  .conteudo { max-width: 54rem; margin: 0 auto; }
  h1 { font-size: 1.4rem; margin: 0 0 .25rem; }
  h2 { font-size: 1rem; margin: 0 0 .6rem; }
  .sub { color: var(--tinta2); margin-bottom: 1rem; font-size: .9rem; }
  a { color: var(--link); }
  .cartao { background: var(--cartao); border-radius: 8px; box-shadow: 0 1px 3px rgba(0,0,0,.12);
            padding: 1rem; margin-bottom: 1rem; }
  .linha { font-size: .9rem; margin: .35rem 0; }
  .rot { color: var(--tinta2); }
  .alerta { color: var(--alerta); font-weight: 600; }
  .ok { color: var(--ok); font-weight: 600; }
  .barra { display: flex; gap: .5rem; flex-wrap: wrap; align-items: center; }
  input { padding: .45rem .6rem; border: 1px solid var(--campo); border-radius: 6px; font: inherit;
          width: 18rem; max-width: 100%; background: var(--cartao); color: var(--tinta); }
  button { padding: .45rem .8rem; border: 1px solid var(--campo); border-radius: 6px; cursor: pointer;
           font: inherit; font-size: .875rem; background: var(--cartao); color: var(--tinta); }
  button:disabled { opacity: .5; cursor: default; }
  .chave { display: flex; align-items: center; gap: 1rem; flex-wrap: wrap; }
  #b-ligar { font-size: 1rem; font-weight: 600; padding: .6rem 1.2rem; color: #fff; border: 0;
             background: var(--desligado); min-width: 15rem; }
  #b-ligar.ligado { background: var(--ligado); }
  .msg { margin-top: .6rem; font-size: .9rem; min-height: 1.2em; }
  table { border-collapse: collapse; width: 100%; font-size: .88rem; }
  th, td { text-align: left; padding: .35rem .5rem; border-bottom: 1px solid var(--borda); vertical-align: top; }
  th { color: var(--tinta2); font-weight: 600; }
  td.acao { width: 1%; white-space: nowrap; }
  ul { margin: .2rem 0 0; padding-left: 1.2rem; font-size: .9rem; }
  li { margin: .25rem 0; }
  .nota { color: var(--tinta2); font-size: .82rem; margin-top: .5rem; }
</style>
</head>
<body>
<div class="conteudo">
<h1>Alerta da câmara climática</h1>
<div class="sub">Roda neste PC e lê o <a id="link-monitor" href="#">monitor da câmara</a> a cada minuto.</div>

<div class="cartao">
  <div class="chave">
    <button id="b-ligar">…</button>
    <span id="chave-txt" class="rot"></span>
  </div>
  <div class="msg" id="msg-ligar" role="status"></div>
</div>

<div class="cartao">
  <h2>Situação</h2>
  <div class="linha"><span class="rot">Monitor:</span> <span id="monitor">…</span></div>
  <div class="linha"><span class="rot">Câmara:</span> <span id="camara">…</span></div>
  <div class="linha"><span class="rot">Eventos:</span> <span id="eventos">…</span></div>
  <div class="linha"><span class="rot">Temperatura:</span> <span id="temperatura">…</span></div>
  <div class="linha"><span class="rot">Alarmes do controlador:</span> <span id="alarmes">…</span></div>
</div>

<div class="cartao">
  <h2>Regras</h2>
  <ul id="regras"></ul>
</div>

<div class="cartao">
  <h2 id="tit-destinos">Quem recebe</h2>
  <table><tbody id="destinos"></tbody></table>
  <div class="barra" style="margin-top:.7rem">
    <input id="email" type="email" placeholder="nome@datacom.com.br" autocomplete="email">
    <button id="b-adicionar">Adicionar</button>
    <button id="b-teste">Enviar e-mail de teste</button>
  </div>
  <div class="msg" id="msg-email" role="status"></div>
  <div class="linha nota"><span class="rot">Servidor:</span> <span id="servidor"></span> ·
    <span class="rot">remetente:</span> <span id="remetente"></span></div>
  <div class="linha nota"><span class="rot">Último envio:</span> <span id="envio">…</span></div>
</div>

<div class="cartao">
  <h2>Alertas desde que o serviço iniciou</h2>
  <table><thead><tr><th>Quando</th><th>Alerta</th><th>E-mail</th></tr></thead>
    <tbody id="historico"></tbody></table>
  <div class="nota">Histórico completo em <span id="pasta"></span>\alertas.log</div>
</div>
</div>

<script>
const $ = id => document.getElementById(id);
const num = v => v == null ? '—' : v.toLocaleString('pt-BR', {minimumFractionDigits: 1, maximumFractionDigits: 1});
const p2 = n => String(n).padStart(2, '0');
const quando = s => { const d = new Date(s * 1000);
  return p2(d.getDate()) + '/' + p2(d.getMonth() + 1) + ' ' + p2(d.getHours()) + ':' + p2(d.getMinutes()); };
const min = s => Math.round(s / 60);
let ligado = false;

function msg(id, texto, ruim) { const m = $(id); m.textContent = texto; m.className = 'msg' + (ruim ? ' alerta' : ''); }
function pinta(id, texto, classe) { const e = $(id); e.textContent = texto; e.className = classe || ''; }
function celula(tr, texto, classe) { const td = document.createElement('td'); td.textContent = texto;
  if (classe) td.className = classe; tr.appendChild(td); return td; }

async function atualizar() {
  let j;
  try { j = await (await fetch('/api/estado')).json(); }
  catch (e) { pinta('monitor', 'serviço de alerta fora do ar', 'alerta'); return; }
  ligado = j.ligado;
  const b = $('b-ligar');
  b.textContent = ligado ? 'Notificações LIGADAS' : 'Notificações desligadas';
  b.className = ligado ? 'ligado' : '';
  $('chave-txt').textContent = ligado
    ? 'Os alertas vão por e-mail. Clique para desligar.'
    : 'O serviço segue vigiando e anota o que teria avisado, mas não manda e-mail. Clique para ligar.';
  $('link-monitor').href = j.monitor + '/camara';
  $('pasta').textContent = j.pasta;

  const u = j.ultima, c = j.coleta;
  if (c.ok === false) pinta('monitor', '⚠ sem resposta desde ' + quando(c.quando) + ': ' + c.erro, 'alerta');
  else if (!u) pinta('monitor', c.ok ? 'respondendo, mas sem leituras nos últimos minutos' : 'aguardando a primeira consulta', c.ok ? 'alerta' : '');
  else if (j.agora - u.ts > j.sem_dados_min * 60)
    pinta('monitor', '⚠ sem leitura nova desde ' + quando(u.ts) + ' — os alertas não funcionam enquanto isso', 'alerta');
  else pinta('monitor', 'ok, última leitura ' + quando(u.ts), 'ok');

  if (u) {
    pinta('camara', (u.perfil || '?') + ' · ' + (u.estado || '?') + ' · step ' + (u.step == null ? '?' : u.step)
      + ' — PV ' + num(u.t_pv) + ' °C, SP ' + num(u.t_sp) + ' °C');
    const evs = [['ev_chamber', 'CHAMBER'], ['ev_humidity', 'HUMIDITY'], ['ev_purge', 'DRY AIR PURGE']]
      .map(([k, n]) => n + ' ' + (u[k] == null ? '—' : u[k] ? 'ON' : 'OFF')).join(' · ');
    pinta('eventos', evs + (j.ev_alertados.length ? '  (⚠ desligado: ' + j.ev_alertados.join(', ') + ')' : ''),
          j.ev_alertados.length ? 'alerta' : '');
    pinta('alarmes', u.alarmes || 'nenhum', u.alarmes ? 'alerta' : '');
  } else { pinta('camara', '—'); pinta('eventos', '—'); pinta('alarmes', '—'); }

  const t = j.temperatura;
  if (t.em_alerta) pinta('temperatura', '⚠ em alerta' + (t.normal_desde
      ? ', perto do setpoint há ' + min(j.agora - t.normal_desde) + ' min' : ''), 'alerta');
  else if (t.fora_desde) pinta('temperatura', '⚠ acima do limite há ' + min(j.agora - t.fora_desde)
      + ' min (avisa com ' + t.minutos + ')', 'alerta');
  else if (u && u.t_pv != null && u.t_sp != null)
    pinta('temperatura', 'sob controle (PV − SP = ' + num(u.t_pv - u.t_sp) + ' °C)', 'ok');
  else pinta('temperatura', '—');

  const ul = $('regras'); ul.textContent = '';
  for (const r of j.regras) { const li = document.createElement('li'); li.textContent = r; ul.appendChild(li); }

  $('tit-destinos').textContent = 'Quem recebe (' + j.destinos.length + ')';
  const td = $('destinos'); td.textContent = '';
  if (!j.destinos.length) { const tr = document.createElement('tr'); celula(tr, 'Nenhum e-mail ainda.'); td.appendChild(tr); }
  for (const e of j.destinos) {
    const tr = document.createElement('tr'); celula(tr, e);
    const bt = document.createElement('button'); bt.textContent = 'Remover';
    bt.onclick = () => post('/api/destinos/remover', {email: e}, 'msg-email', bt);
    celula(tr, '', 'acao').appendChild(bt); td.appendChild(tr);
  }
  $('servidor').textContent = j.servidor; $('remetente').textContent = j.remetente;
  const v = j.envio;
  if (v.ok === null) pinta('envio', 'nenhum desde que o serviço iniciou');
  else if (v.ok) pinta('envio', 'funcionou (' + v.tipo + ', ' + quando(v.quando) + ')', 'ok');
  else pinta('envio', '⚠ falhou (' + v.tipo + ', ' + quando(v.quando) + '): ' + v.erro, 'alerta');

  const th = $('historico'); th.textContent = '';
  if (!j.historico.length) { const tr = document.createElement('tr'); celula(tr, 'Nenhum.').colSpan = 3; th.appendChild(tr); }
  for (const h of j.historico) {
    const tr = document.createElement('tr'), grave = h.tipo === 'temperatura' || h.tipo === 'evento';
    celula(tr, quando(h.ts)); celula(tr, h.texto, grave ? 'alerta' : 'ok');
    celula(tr, h.email, h.email.startsWith('falhou') ? 'alerta' : ''); th.appendChild(tr);
  }
}

async function post(rota, corpo, idMsg, botao) {
  if (botao) botao.disabled = true;
  try {
    const r = await fetch(rota, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(corpo)});
    const j = await r.json(); msg(idMsg, j.msg, !j.ok);
  } catch (e) { msg(idMsg, 'Sem resposta do serviço.', true); }
  if (botao) botao.disabled = false;
  atualizar();
}
$('b-ligar').onclick = e => post('/api/ligar', {ligado: !ligado}, 'msg-ligar', e.target);
function adicionar() {
  const email = $('email').value.trim();
  if (!email) { msg('msg-email', 'Digite o e-mail.', true); $('email').focus(); return; }
  post('/api/destinos/adicionar', {email}, 'msg-email', $('b-adicionar')).then(() => { $('email').value = ''; });
}
$('b-adicionar').onclick = adicionar;
$('email').addEventListener('keydown', e => { if (e.key === 'Enter') adicionar(); });
$('b-teste').onclick = e => { msg('msg-email', 'Enviando o e-mail de teste…'); post('/api/teste', {}, 'msg-email', e.target); };
atualizar();
setInterval(atualizar, 20000);
</script>
</body>
</html>
"""

if __name__ == "__main__":
    main()
