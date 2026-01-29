# GROBID_Translate
# grobid_translate（GROBID + LibreTranslate で論文PDFを構造化して日本語HTML化）

英語論文PDFを **GROBID** で構造化（TEI XML）→ 章・段落単位で **LibreTranslate** で日本語翻訳 → 原文も折りたたみで残した **HTML** を生成します。  
（レイアウト再現ではなく、文章構造の再現を重視）

---

## 目次

- [ディレクトリ構成](#ディレクトリ構成)
- [前提](#前提)
- [セットアップ](#セットアップ)
- [使い方](#使い方)
- [トラブルシューティング](#トラブルシューティング)
- [停止方法](#停止方法)
- [注意](#注意)

---

## ディレクトリ構成

例：

- `docker-compose.yml`：GROBID / LibreTranslate 起動
- `translate_paper.py`：PDF → TEI → 翻訳 → HTML
- `requirements.txt`：Python依存（torch不要）
- `cache_translations.json`：翻訳キャッシュ（自動生成）
- `translated.html`：出力HTML（自動生成）

---

## 前提

- Docker Desktop（Docker Engine が動作していること）
- Python 3.10+ 推奨
- （Windowsの場合）PowerShell / CMD どちらでもOK

---

## セットアップ

### 1) 作業ディレクトリへ移動

例：

```powershell
cd C:\Users\shino\Desktop\grobid_trasnslate
```

---

### 2) Dockerで GROBID + LibreTranslate を起動

#### `docker-compose.yml`（推奨例）

```yaml
services:
  grobid:
    image: grobid/grobid:0.8.2.1-crf
    ports:
      - "8070:8070"
    restart: unless-stopped

  libretranslate:
    image: libretranslate/libretranslate:latest
    ports:
      - "5000:5000"
    command: ["--host", "0.0.0.0", "--port", "5000", "--load-only", "en,ja"]
    restart: unless-stopped
```

起動：

```powershell
docker compose down
docker compose pull
docker compose up -d
```

---

### 3) 起動確認

GROBID：

```powershell
curl http://localhost:8070/api/isalive
```

LibreTranslate（Windows PowerShell では `curl` が別名になる場合があるため `curl.exe` 推奨）：

```powershell
curl.exe http://127.0.0.1:5000/languages
```

---

### 4) Python 仮想環境の作成 & 依存インストール

（まだ venv を作っていない場合）

```powershell
python -m venv venv
.\venv\Scripts\activate
```

依存インストール：

```powershell
pip install -r requirements.txt
```

#### `requirements.txt`（例）

```txt
requests>=2.31
lxml>=5.0
tqdm>=4.66
jinja2>=3.1
```

---

## 使い方

### 1) 翻訳してHTMLを生成（標準）

```powershell
python translate_paper.py "your_paper.pdf" --out translated.html
```

生成物：

- `translated.html`：日本語本文 + 原文（折りたたみ）
- `cache_translations.json`：翻訳キャッシュ（同じ段落は再翻訳しない）

---

### 2) LibreTranslate のURLを明示（推奨：127.0.0.1）

```powershell
python translate_paper.py "your_paper.pdf" --lt-url http://127.0.0.1:5000 --out translated.html
```

---

### 3) 翻訳せずに抽出だけ（デバッグ用）

```powershell
python translate_paper.py "your_paper.pdf" --translate none --out extracted_only.html
```

---

## トラブルシューティング

### LibreTranslate が `Empty reply from server` になる

PowerShell の `curl` ではなく `curl.exe` で確認：

```powershell
curl.exe -v http://127.0.0.1:5000/languages
```

ログ確認：

```powershell
docker compose logs --tail 200 libretranslate
```

---

### GROBID が 500 を返す

ログ確認：

```powershell
docker compose logs --tail 200 grobid
```

---

### コンテナが起動しているか確認

```powershell
docker compose ps
```

---

## 停止方法

```powershell
docker compose down
```

---

## 注意

- LibreTranslate は無料で便利ですが、専門文は改善余地があります（必要ならローカルLLM/DeepL/Googleなどへ差し替え可能）。
- PDFがスキャン画像のみの場合、GROBIDで抽出できないことがあります（OCRを先に実行すると改善する場合があります）。
