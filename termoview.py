"""
**File: termoview.py**

**Descrição**
	Alinhamento manual de termografias sobre a vista 2D da placa, no mesmo
	"Viewer PCB & 3D" do pcbview.py.

	Sobe o pcbview com um gancho a mais (``termoview_gancho.js``) e serve a
	pasta das termografias. No navegador, cada foto visível (DC_*.jpg) é
	enquadrada à mão sobre a placa (4 cantos com perspectiva e/ou pares de
	pontos foto ↔ pad), as sombras são recortadas, e a térmica (IR_*.jpg)
	segue a foto. Com a lista de componentes, a página tira max/média de cada
	um por condição (com carga, sem carga...) e grava um CSV.

	O que fica gravado na pasta das termografias:
		alinhamento_termografia.json      enquadramento, sombras, lista de componentes
		alinhamento_termografia.json.bak  versão anterior
		temperaturas_por_componente.csv   resultado (quando pedido na página)

	O que é lido de lá, se existir:
		componentes.txt   lista inicial de componentes (designadores separados por
		                  espaço, vírgula ou linha; '#' comenta até o fim da linha).
		                  Vale quando o alinhamento ainda não tem lista; depois o
		                  botão "↺ componentes.txt" do painel recarrega.

	Pares DC/IR: IR_n.jpg com DC_(n+1).jpg na mesma pasta (padrão da FLIR E30).
	A condição de cada foto vem do nome da subpasta ("sem carga"); fotos na raiz
	ficam como "com carga". Dá para trocar na página.

**Uso**

	python termoview.py "C:\\Testes\\VHW pd4302\\Termografia" C:\\Projetos\\089100_PROJ

**Requisitos**
	Só a biblioteca padrão (o raw da FLIR é decodificado aqui mesmo).
"""

import argparse
import json
import math
import os
import re
import struct
import sys
import threading
import time

import pcbview

AQUI = os.path.dirname(os.path.abspath(__file__))
GANCHO = os.path.join(AQUI, 'termoview_gancho.js')
ARQ_ALINHAMENTO = 'alinhamento_termografia.json'
ARQ_COMPONENTES = 'componentes.txt'
ARQ_RESULTADO = 'temperaturas_por_componente.csv'
PASTAS_IGNORADAS = re.compile(r'^(anotado|other|termo_cache|__pycache__)$', re.I)
CONDICAO_RAIZ = 'com carga'


# ----------------------------------------------------------------------
# FLIR: bloco FFF dentro dos APP1 do JPEG (mesma conta do exiftool)
# ----------------------------------------------------------------------

def _fff(caminho):
	with open(caminho, 'rb') as fh:
		b = fh.read()
	i, out = 2, b''
	while i < len(b) and b[i] == 0xFF:
		m = b[i + 1]
		n = struct.unpack('>H', b[i + 2:i + 4])[0]
		seg = b[i + 4:i + 2 + n]
		if m == 0xE1 and seg.startswith(b'FLIR'):
			out += seg[8:]
		if m == 0xDA:
			break
		i += 2 + n
	if out[:4] != b'FFF\x00':
		raise ValueError('%s: sem dado radiometrico' % os.path.basename(caminho))
	return out


def _registros(fff):
	nrec = struct.unpack('>I', fff[0x1c:0x20])[0] or 32
	recs = {}
	for k in range(nrec):
		e = fff[0x40 + 32 * k:0x40 + 32 * (k + 1)]
		if len(e) < 32:
			break
		tipo, _, _, _, off, ln = struct.unpack('>HHIIII', e[:20])
		if tipo and tipo not in recs:
			recs[tipo] = fff[off:off + ln]
	return recs


def ler_flir(caminho):
	"""Temperaturas (degC, lista linha a linha), dimensões, parâmetros e caixa da tela."""
	r = _registros(_fff(caminho))
	ci, raw = r[32], r[1]
	f = lambda o: struct.unpack('<f', ci[o:o + 4])[0]
	w, h = struct.unpack('<HH', raw[2:6])
	px = struct.unpack('<%dH' % (w * h), raw[32:32 + 2 * w * h])
	p = dict(E=f(0x20), OD=f(0x24), RTemp=f(0x28) - 273.15, ATemp=f(0x2c) - 273.15,
			 IRWTemp=f(0x30) - 273.15, IRT=f(0x34), RH=f(0x3c) * 100,
			 R1=f(0x58), B=f(0x5c), F=f(0x60), A1=f(0x70), A2=f(0x74), B1=f(0x78), B2=f(0x7c),
			 X=f(0x80), O=struct.unpack('<i', ci[0x308:0x30c])[0], R2=f(0x30c),
			 modelo=ci[0xd4:0xf4].split(b'\x00')[0].decode('latin-1'))
	at = p['ATemp']
	h2o = (p['RH'] / 100) * math.exp(1.5587 + 0.06939 * at - 0.00027816 * at ** 2 + 0.00000068455 * at ** 3)
	sod = math.sqrt(p['OD'] / 2)
	tau = (p['X'] * math.exp(-sod * (p['A1'] + p['B1'] * math.sqrt(h2o)))
		   + (1 - p['X']) * math.exp(-sod * (p['A2'] + p['B2'] * math.sqrt(h2o))))
	planck = lambda t: p['R1'] / (p['R2'] * (math.exp(p['B'] / (t + 273.15)) - p['F'])) - p['O']
	E, IRT = p['E'], p['IRT']
	atm, refl, wind = planck(at), planck(p['RTemp']), planck(p['IRWTemp'])
	k = 1.0 / (E * tau * IRT * tau)
	sub = ((1 - tau) / E / tau * atm + (1 - tau) / E / tau / IRT / tau * atm
		   + (1 - IRT) / E / tau / IRT * wind + (1 - E) / E * refl)
	temps = []
	for v in px:
		obj = v * k - sub
		temps.append(round(p['B'] / math.log(p['R1'] / (p['R2'] * (obj + p['O'])) + p['F']) - 273.15, 2))
	box = None
	mi = r.get(33)
	if mi and len(mi) >= 0x38:
		box = list(struct.unpack('<hhhh', mi[0x30:0x38]))
	return {'w': w, 'h': h, 't': temps, 'box': box,
			'param': {k2: (round(v, 4) if isinstance(v, float) else v) for k2, v in p.items()
					  if k2 in ('E', 'OD', 'RTemp', 'ATemp', 'RH', 'modelo')}}


# ----------------------------------------------------------------------
# Pasta das termografias
# ----------------------------------------------------------------------

def listar_pares(pasta):
	"""Pares IR/DC da pasta e subpastas, com o registro IR->DC se houver resumo."""
	pares = []
	for raiz, dirs, nomes in os.walk(pasta):
		dirs[:] = sorted(d for d in dirs if not PASTAS_IGNORADAS.match(d))
		resumo = {}
		cam_resumo = os.path.join(raiz, 'anotado', 'resumo.json')
		if os.path.isfile(cam_resumo):
			try:
				with open(cam_resumo, encoding='utf-8') as fh:
					resumo = json.load(fh)
			except (OSError, ValueError):
				resumo = {}
		rel_pasta = os.path.relpath(raiz, pasta).replace('\\', '/')
		rel_pasta = '' if rel_pasta == '.' else rel_pasta
		for nome in sorted(nomes):
			m = re.match(r'^IR_(\d+)\.jpe?g$', nome, re.I)
			if not m:
				continue
			n = int(m.group(1))
			dc = None
			for cand in ('DC_%d.jpg' % (n + 1), 'DC_%04d.jpg' % (n + 1)):
				if os.path.isfile(os.path.join(raiz, cand)):
					dc = cand
					break
			junta = lambda x: (rel_pasta + '/' + x) if rel_pasta else x
			reg = (resumo.get(nome) or {}).get('registro')
			pares.append({
				'id': junta(nome), 'ir': junta(nome), 'dc': junta(dc) if dc else None,
				'pasta': rel_pasta, 'condicao_padrao': rel_pasta or CONDICAO_RAIZ,
				'registro': reg,
				'hora': time.strftime('%d/%m %H:%M', time.localtime(os.path.getmtime(os.path.join(raiz, nome)))),
			})
	return pares


def ler_componentes(pasta):
	"""Texto do componentes.txt da pasta (None se não houver)."""
	cam = os.path.join(pasta, ARQ_COMPONENTES)
	if not os.path.isfile(cam):
		return None
	with open(cam, 'rb') as fh:
		bruto = fh.read()
	for cod in ('utf-8-sig', 'cp1252'):
		try:
			return bruto.decode(cod).replace('\r\n', '\n')
		except UnicodeDecodeError:
			pass
	return bruto.decode('latin-1')


class Rotas:
	"""Rotas /termo/* que o pcbview atende por extensão."""

	TIPOS = {'.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png', '.json': 'application/json'}

	def __init__(self, pasta):
		self.pasta = os.path.abspath(pasta)
		self.cache_ir = {}
		self.trava = threading.Lock()

	def _dentro(self, rel):
		from urllib.parse import unquote
		cam = os.path.realpath(os.path.join(self.pasta, unquote(rel).replace('/', os.sep)))
		if os.path.commonpath([cam, os.path.realpath(self.pasta)]) != os.path.realpath(self.pasta):
			return None
		return cam

	def _json(self, h, obj):
		h._envia(json.dumps(obj, ensure_ascii=False).encode('utf-8'), 'application/json; charset=utf-8')

	def get(self, h, caminho):
		if caminho == '/termo/lista.json':
			self._json(h, {'pasta': self.pasta, 'pares': listar_pares(self.pasta),
						   'componentes': ler_componentes(self.pasta)})
			return True
		if caminho == '/termo/alinhamento.json':
			cam = os.path.join(self.pasta, ARQ_ALINHAMENTO)
			if os.path.isfile(cam):
				with open(cam, 'rb') as fh:
					h._envia(fh.read(), 'application/json; charset=utf-8')
			else:
				self._json(h, {})
			return True
		if caminho.startswith('/termo/ir/'):
			cam = self._dentro(caminho[len('/termo/ir/'):])
			if not cam or not os.path.isfile(cam):
				return False
			chave = (cam, os.path.getmtime(cam))
			with self.trava:
				dado = self.cache_ir.get(chave)
			if dado is None:
				try:
					dado = json.dumps(ler_flir(cam)).encode('utf-8')
				except Exception as erro:          # foto sem raw: avisa a página
					self._json(h, {'erro': str(erro)})
					return True
				with self.trava:
					self.cache_ir[chave] = dado
			h._envia(dado, 'application/json')
			return True
		if caminho.startswith('/termo/arq/'):
			cam = self._dentro(caminho[len('/termo/arq/'):])
			ext = os.path.splitext(cam or '')[1].lower()
			if not cam or ext not in self.TIPOS or not os.path.isfile(cam):
				return False
			with open(cam, 'rb') as fh:
				h._envia(fh.read(), self.TIPOS[ext])
			return True
		return False

	def _mesma_pasta(self, h):
		"""A página diz de que pasta veio (X-Termo-Pasta). Uma aba antiga, aberta
		quando outro termoview usava esta porta, não pode gravar aqui."""
		from urllib.parse import unquote
		dela = unquote(h.headers.get('X-Termo-Pasta') or '')
		if dela and os.path.normcase(os.path.abspath(dela)) == os.path.normcase(self.pasta):
			return True
		dados = json.dumps({'erro': 'pasta diferente', 'pasta_da_pagina': dela or None,
							'pasta_do_servidor': self.pasta}, ensure_ascii=False).encode('utf-8')
		h.send_response(409)
		h.send_header('Content-Type', 'application/json; charset=utf-8')
		h.send_header('Content-Length', str(len(dados)))
		h.end_headers()
		h.wfile.write(dados)
		return False

	def post(self, h, caminho, corpo):
		if caminho in ('/termo/alinhamento.json', '/termo/resultado.csv') and not self._mesma_pasta(h):
			return True
		if caminho == '/termo/alinhamento.json':
			try:
				obj = json.loads(corpo.decode('utf-8'))
			except ValueError as erro:
				h.send_error(400, 'JSON invalido: %s' % erro)
				return True
			cam = os.path.join(self.pasta, ARQ_ALINHAMENTO)
			with self.trava:
				if os.path.isfile(cam):
					os.replace(cam, cam + '.bak')
				tmp = cam + '.tmp'
				with open(tmp, 'w', encoding='utf-8') as fh:
					json.dump(obj, fh, ensure_ascii=False, indent=1)
				os.replace(tmp, cam)
			self._json(h, {'ok': True, 'arquivo': cam})
			return True
		if caminho == '/termo/resultado.csv':
			cam = os.path.join(self.pasta, ARQ_RESULTADO)
			with open(cam, 'wb') as fh:
				fh.write(b'\xef\xbb\xbf' + corpo)
			self._json(h, {'ok': True, 'arquivo': cam})
			return True
		return False


def main(argv=None):
	ap = argparse.ArgumentParser(description='Alinha termografias sobre a vista 2D da placa.')
	ap.add_argument('pasta', help='pasta com os IR_*.jpg / DC_*.jpg (subpastas = condições)')
	ap.add_argument('projeto', help='pasta do projeto Altium (com o .PcbDoc)')
	ap.add_argument('--viewer', help='caminho do Viewer_PCB_3D.html')
	ap.add_argument('--porta', type=int, default=pcbview.PORTA_PADRAO + 1)
	ap.add_argument('--sem-navegador', action='store_true', help='so sobe o servidor, sem abrir aba')
	args = ap.parse_args(argv)

	rotas = Rotas(args.pasta)
	n = len(listar_pares(rotas.pasta))
	url = pcbview.abrir(args.projeto, viewer=args.viewer, porta=args.porta,
						abrir_navegador=not args.sem_navegador, extras_js=(GANCHO,), rotas=rotas)
	print('termoview: %d foto(s) IR em %s' % (n, rotas.pasta))
	print('termoview: servindo em %s' % url)
	print('termoview: deixe esta janela aberta enquanto usar (Ctrl+C encerra)')
	try:
		threading.Event().wait()
	except KeyboardInterrupt:
		print('\ntermoview: encerrado')
	return 0


if __name__ == '__main__':
	sys.exit(main())
