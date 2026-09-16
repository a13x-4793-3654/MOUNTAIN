# MOUNTAIN アプリ（最初の1機能：契約の一覧・詳細）

設計書（ワークブック v42）の DDL をもとに作った、実際に動くアプリの土台です。
「契約一覧」→「契約詳細（基本情報・紐付：会社／名義／口座）」までを、実データベースで動く形で用意しています。

## 構成

```
app/
├─ docker-compose.yml     … db + api + web を一括起動
├─ .env.sample            … 環境変数のサンプル（コピーして .env に）
├─ db/
│  ├─ schema.sql          … 49テーブルの PostgreSQL スキーマ（設計 DDL 由来）
│  └─ seed.sql            … 動作確認用のデモデータ（本番データではありません）
├─ backend/               … FastAPI（Python）REST API
│  └─ app/
│     ├─ main.py          … /api/health ＋ ルーター登録
│     └─ routers/
│        ├─ contracts.py  … GET /api/contracts, GET /api/contracts/{id}
│        └─ meta.py       … GET /api/masters/{category}（区分・状態の選択肢）
└─ frontend/              … React + TypeScript + Fluent UI（Azure/D365 風）
   └─ src/
      ├─ components/Layout.tsx     … 上部バー＋左ナビ
      ├─ pages/ContractsList.tsx   … 契約一覧（検索・絞り込み）
      └─ pages/ContractDetail.tsx  … 契約詳細（タブ：基本情報／紐付…）
```

## 技術スタック

- フロント：React 18 + TypeScript + Vite + Fluent UI v9（Microsoft デザイン）
- API：Python FastAPI + SQLAlchemy（psycopg3）
- DB：PostgreSQL 16（pgcrypto / pg_trgm）

## 起動方法（Docker がある環境。例：mountain-df）

```bash
cp .env.sample .env          # 必要に応じてパスワード等を変更
docker compose up -d --build
```

- 初回起動時、`db/schema.sql`（テーブル作成）→ `db/seed.sql`（デモデータ）が自動で流し込まれます。
- 画面：`http://<ホスト>:8080/`
- API：`http://<ホスト>:8080/api/contracts`（web コンテナの nginx が /api を api コンテナへ中継）

## 主な API

| メソッド | パス | 説明 |
|---|---|---|
| GET | `/api/health` | 稼働確認（DB 接続可否も返す） |
| GET | `/api/contracts?q=&status=&category=` | 契約一覧（検索・絞り込み）。既定は終了日が近い順 |
| GET | `/api/contracts/{id}` | 契約詳細（会社・名義・口座の紐付、外部管理番号、フラグ） |
| GET | `/api/masters/{category}` | 選択肢マスタ（例：`contract_status` / `contract_category`） |

## Brew（パスワード再発行サポート）

ログイン画面のリンクから `/brew` を開きます。MOUNTAIN のサインインや利用権限は不要で、
MSAL の初期化に失敗している場合もアクセスできます。本人情報の照合、登録済みメール／電話への
確認コード送信、本人確認、担当者の承認を経て、単回使用の Entra TAP を受け取ります。
通常のパスワードを直接変更する機能ではありません。

承認画面は `/brew/approvals` です。Entra サインインと `BREW_APPROVER_GROUP_ID` の所属で
許可され、MOUNTAIN の管理者権限・利用者登録とは独立しています。
申請・承認履歴は MOUNTAIN の PostgreSQL に保存します。
設定と移行上の注意は [設定値リファレンス](../docs/CONFIGURATION.md#brewサインイン復旧サポート) を参照してください。

| メソッド | パス | 説明 |
|---|---|---|
| GET | `/api/brew/session` | Cookie に紐づく申請状況・承認後の TAP |
| POST | `/api/brew/start` | UPN・姓・名の照合と登録済み連絡先の取得 |
| POST | `/api/brew/send-code` | 選択した登録済み連絡先へ確認コードを送信 |
| POST | `/api/brew/verify` | コード照合後に承認を申請 |
| POST | `/api/brew/reset` | ブラウザの申請セッションを終了（申請取り消しではありません） |
| GET | `/api/brew/approvals` | Brew 承認担当者向けの申請一覧（TAP 非表示） |
| POST | `/api/brew/approvals/{request_id}/decision` | 承認・却下（Brew 承認グループのみ） |

## 開発（ローカル・Docker なしでも可）

- フロント：`cd frontend && npm install && npm run dev`（`http://localhost:5173`、`/api` は 8000 へプロキシ）
- API：`cd backend && pip install -r requirements.txt && uvicorn app.main:app --reload`
  - DB は別途 PostgreSQL が必要。`DATABASE_URL` 環境変数で接続先を指定。

## メモ

- Brew の画面回帰テスト：`cd frontend` → `npm ci` → `npx playwright install chromium` →
  `npm run test:brew`。Graph／PBX／API の実通信はモックし、TAP は実発行しません。
- Brew のバックエンド回帰テスト：`cd backend` → `pip install -r requirements.txt` →
  `python -m unittest discover -s tests -p "test_brew*.py" -v`。
  PostgreSQL の同時実行テストは専用の空の検証 DB を `BREW_TEST_DATABASE_URL` に指定した場合のみ実行します。
  業務 DB・本番 DB は絶対に指定しないでください。通常の単体テストはインメモリ DB と外部 API のモックを使用します。

- `person_phones` テーブルは Q54（名義の電話番号は保持しない）方針によりコメントで無効化しています（有効テーブルは 49）。
- 口座番号・カード番号は本スライスでは「マスク済み表示」のみを扱います（暗号化した実値の開示は今後のフェーズ）。
- 本番のリバースプロキシ（mountain-proxy）配下に載せる場合は、外側 nginx から web コンテナへ proxy_pass する構成に切り替えます。
