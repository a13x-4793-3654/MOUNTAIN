# MOUNTAIN

社内業務システムの総合コードネーム、および各コンポーネントを収めるモノレポです。

マイクロサービスとして構成し、各サービスには**長野県の山岳名**をコードネームとして付与します。

- **業務アプリと Bot の実行基盤はオンプレミス設置が前提**です。
  業務アプリの基盤は OSS を中心に構成し、認証・復旧・監査取得には Entra ID / Microsoft Graph、
  任意のユーザー管理には Active Directory、通知には Exchange Online / Teams を連携します。
  業務処理と監視データの保存・定期収集はオンプレミス側で実施します。
  Teams Bot の接続には、追加で Microsoft Teams と Azure Bot の接続登録を利用します
  （Bot の実行は Dokploy 上で、Azure App Service 等は不要です）。
- サービス間の整合性は **Saga パターン**で担保します。

---

## リポジトリ構成

```
MOUNTAIN/
├── app/                     業務アプリ本体（React + FastAPI + PostgreSQL）
│   ├── docker-compose.yml   db + api + web を一括起動
│   ├── docker-compose.monitor.yml  本番用・明示的に追加する緊急アカウント監視
│   ├── docker-compose.jit.yml      本番用・明示的に追加する JIT 付与ワーカー
│   ├── .env.sample          環境変数テンプレート
│   ├── db/                  スキーマ (49 テーブル) と初期データ
│   ├── backend/             FastAPI (Python)
│   └── frontend/            React + TypeScript + Vite + Fluent UI v9
│
├── services/                PBX 側などの周辺サービス
│   ├── alps/                ALPS: 電話番号照会・着信拒否判定・Teams 通知
│   │   ├── agi-bin/                 →  /var/lib/asterisk/agi-bin/
│   │   └── var_www_html/cti_apis/   →  /var/www/html/cti_apis/
│   └── teams-bot/           Teams 応答 Bot・任意の契約検索（Docker / Dokploy）
│
├── docs/
│   ├── CONFIGURATION.md     ★ 設定値リファレンス（全コンポーネント）
│   ├── design/              DB 設計書（DDL・ER 図）と精査結果
│   └── 差し込み印刷_*       帳票テンプレート作成リファレンス
│
└── mock/index.html          画面構成の HTML モック
```

> **インフラ定義（`infra/`）はこのリポジトリに含めていません。**
> 社内ホスト名・内部 IP・Proxmox 接続情報を含むため、
> Private リポジトリ **`MOUNTAIN-infra`** に分離して管理しています。
> （Proxmox 上への VM 自動作成、Docker 導入、nginx による TLS 終端・リバースプロキシ配置）

---

## サービス一覧

| コードネーム | 役割 | 状態 |
| --- | --- | :---: |
| — | **業務アプリ本体**（契約・名義・口座・請求・訴訟の画面と API） | ✅ 実装済み |
| **ALPS** | 企業情報・電話番号の管理。FreePBX に着信した番号を照会し、Teams へ着信カードを送信 | ✅ 実装済み |
| — | **Teams Bot**。Dokploy 上の応答 Bot と、本人の権限による個人チャットでの契約検索 | ✅ 実装済み（検索は OAuth 設定・再配備が必要） |
| **Brew** | ログイン不要のサインイン復旧申請・本人確認・専用承認グループによる TAP 発行 | ✅ 実装済み |
| **AD ユーザー管理** | 本人のパスワード変更、専用操作担当の編集、管理者承認付きセキュリティ記述子変更 | 接続設定が必要 |
| ASAMA | 契約名義（住所・生年月日・性別）の管理 | 設計のみ |
| HODAKA | 銀行口座・クレジットカードの管理 | 設計のみ |
| ENA | 請求・支払の管理 | 設計のみ |
| KOKUSHI | ワークフローの管理。申請に必要なデータと承認後の挙動を画面上で設計可能にする | 設計のみ |
| CHAUSU | 契約の管理 | 設計のみ |
| TOGAKUSHI | 契約文書の管理。実ファイルは RustFS に暗号化して格納 | 設計のみ |
| ONTAKE | 契約上で発生したやり取りの管理 | 設計のみ |
| SHIGA | 契約上で発生した裁判関連の管理 | 設計のみ |

> 現時点では、ASAMA 〜 SHIGA の責務は**業務アプリ本体（`app/`）にモノリスとして実装**されています。
> 将来的にサービス単位へ切り出す想定です。

---

## 業務アプリ（app/）

契約を軸に、企業・名義・口座／カード・請求・訴訟・電話履歴を一元管理します。

### 技術スタック

| レイヤ | 採用技術 |
| --- | --- |
| フロントエンド | React 18 + TypeScript + Vite + Fluent UI v9 |
| バックエンド | FastAPI (Python) + pydantic-settings |
| データベース | PostgreSQL（49 テーブル） |
| 配信 | nginx（TLS 終端・リバースプロキシ） |
| 実行基盤 | Docker Compose |

### 主な機能

- **契約管理** — 一覧・詳細・ウィザード形式の登録。会社／名義／口座は既存レコードから検索して選択し、
  無ければその場で新規作成して選択に戻る
- **機微情報の保護** — 口座番号・カード番号は暗号化して保存し、
  権限 `action.sensitive.reveal` の保持者のみ復号表示
- **RBAC** — ロール・権限・画面単位のアクセス制御
- **Brew（パスワード再発行サポート）** — ログイン画面から `/brew` へ移動。
  登録済み連絡先の確認コードと承認を経て、一度だけ使える Entra TAP を発行します。
  従業員名が本名と異なる利用者は、紐づけた本人確認用アカウントのサインインと
  Verified ID・Face Check で確認し、承認なしで TAP を受け取れます（C 経路、既定は無効）。
  申請画面はログイン不要、承認画面 `/brew/approvals` は Brew 専用 Entra グループで制御し、
  どちらも MOUNTAIN の利用権限・ユーザー登録を必要としません。
  申請は PostgreSQL に保存し、Vodka／SharePoint には依存しません。
  **既定は無効**です。有効化には [Brew の設定](docs/CONFIGURATION.md#brewサインイン復旧サポート) が必要です。
- **本人確認の事前登録ポータル（準備段階）** — `/brew/enrollment` で Entra サインイン後、
  本人のアカウントと、本人確認事業者による初回登録・復旧の案内、未確定の連携要件を表示します。
  本人確認の事業者は 1 社に統一し（`BREW_VID_ACCEPTED_ISSUER` で指定）、利用者ごとの振り分けは行いません。
  既存 Brew の復旧対象グループで制御し、MOUNTAIN の業務利用権限は必要ありません。
  `BREW_ENROLLMENT_ENABLED` は既定で無効。証明書の保有状態は未確認として扱い、
  **KYC・Face Check・自動 TAP 発行・書類や写真の保存は行いません**。
  サブスクリプションの有効化状態は照会せず、購入済みでも MOUNTAIN への接続完了とは判定しません。
  新規利用者向けの招待・連続60秒以上のビデオ本人確認・初回承認は今後の実装対象です。
  電話またはメールの OTP と人手承認による既存の復旧は維持します。
- **CTI 連携** — 在席状況、留守電、通話録音、内線照会（ALPS の CTI API を利用）。
  ブラウザ内ソフトフォン（SIP over WebSocket）にも対応
- **Active Directory ユーザー管理** — 有効な Entra 利用者は現在のパスワードを使って本人のパスワードを変更できます。
  `/directory` での他者の検索・属性編集・名前変更・移動・生成パスワード再設定には専用の
  `directory_operator` ロールが必要で、管理者の自動兼任はありません。
  すべてのセキュリティ記述子変更は永続申請・最新データ確認・既存管理者の承認して実行が必須です。自己承認は許可します。
  他者の再設定は次回ログオン時変更を必須とし、生成値を開始した操作担当だけに一度だけ開示します。
  属性は AD のスキーマ・委任権限から取得し、システム管理属性や読み取り専用の逆参照は変更しません。
  同一ドメインの複数 DC へ読み取りを自動切替できます。切替後の更新はレコードの再取得・再確認が必要で、
  送信済みか不明な更新は別 DC にも自動再送しません。取得元・更新先 DC を画面と履歴に表示します。
  **既定は無効**です。本人の現在・変更後パスワードは保存せず、生成再設定値だけを独立したキーで短期暗号化保存します。
  [AD 管理の構成](docs/CONFIGURATION.md#active-directory-ユーザー管理)を参照してください。
- **Entra 起点の復旧・オペレータ TAP** — AD 管理画面から権限者が生成パスワードの再設定または
  一回使用型 TAP を発行します。パスワードは構成済みの AD 書き戻しを利用し、Entra の
  次回サインイン時変更要求を設定します。非同期処理の完了を確認するまで生成値を開示せず、
  結果不明時は自動再送しません。**既定は無効**で、委任 Graph 権限・操作者の Entra ロール・
  対象グループ・TAP ポリシーが必要です。パスワード経路には対応ライセンスと実際の書き戻し確認も必要です。
  [設定手順](docs/CONFIGURATION.md#entra-起点のパスワード再設定オペレータ-tap)を参照してください。
- **緊急アカウント監視** — 独立ワーカーで Entra の対話型サインインと関連する監査を5分間隔で収集し、
  1年間保存。管理者画面に収集の鮮度・イベント・通知履歴を表示します。
  読み取り専用アプリと送信専用アプリを分離し、メールと Teams チャネルメールへ通知します。
  **既定は無効・本番の資格情報設定と明示的な起動が必要**です。
  非対話型サインインの網羅や、Graph の送信受付後の実配送は保証しません。
  [設定・運用上の制限](docs/CONFIGURATION.md#緊急アカウント監視)を参照してください。
- **特権ロールの一時付与（JIT）** — グローバル管理者などの Entra ディレクトリロールを、管理者が定義した条件で
  申請・承認（定義ごとに自己承認も可）し、指定時間だけ付与します。申請・承認・定義の保存はパスキーで再認証し、
  ロールを変更する資格情報は非公開の独立ワーカーだけが保持します。ワーカーは再認証の証跡を独自に検証し、
  期限での削除・JIT 以外の割り当ての検出・ハッシュ連鎖の監査ログ・メール/Teams 通知を行います。
  **既定は無効**です。[設定と Entra 側の準備](docs/CONFIGURATION.md#jit特権ロールの一時付与)を参照してください。
- **入力補助** — 郵便番号→住所、銀行・支店検索、法人番号→企業情報の自動入力
- **帳票** — 差し込み印刷テンプレートによる書面生成

### 起動

```bash
cd app
cp .env.sample .env      # 値を設定（docs/CONFIGURATION.md 参照）
docker compose up -d
```

既定では <http://localhost:8080> で起動します。

空のデータベースに接続すると、`AUTO_PROVISION_ENABLED=True`（既定）により
区分マスタ・権限・ロール・着信アナウンス定義・システム利用者が自動生成されます。

### 初期データ

| ファイル | 内容 |
| --- | --- |
| `db/schema.sql` | 49 テーブルの PostgreSQL スキーマ |
| `db/seed.sql` | 開発・検証用のデモデータ（**架空のデータ**。本番データは含みません） |
| `db/seed_prod.sql` | 本番用。業務マスタのみを収録し、サンプル業務データは含みません |
| `db/seed_empty.sql` | 空の初期化用 |

---

## ALPS（services/alps/）

FreePBX / Asterisk 上で動作する CTI 連携コンポーネント群です。

| パス | 役割 |
| --- | --- |
| `agi-bin/alps.py` | **DenyCall Checker** — 着信時に顧客情報 API を照会し、着信拒否判定と音声応答を行う AGI スクリプト。判定結果を Teams へ Adaptive Card で通知します |
| `var_www_html/cti_apis/capis_api.php` | **CTI API** — 内線プレゼンス変更、留守電の一覧・再生・削除、通話録音の一覧・再生、アナウンスの登録・取得・削除 |
| `var_www_html/cti_apis/brew_tap_api.php` | **Brew 確認コード API** — 本人確認用 OTP の音声案内を AMI 経由で発信（TAP 本体は配信しません） |

### 着信拒否判定の流れ

```mermaid
sequenceDiagram
    participant C as 発信者
    participant A as Asterisk (AGI)
    participant V as 顧客情報 API
    participant T as Power Automate / Teams

    C->>A: 着信
    A->>C: 応答 + 開始アナウンス再生
    A->>V: 発信元番号で照会 (X-API-KEY)
    V-->>A: 契約会社 / 弁護士 / 非該当 + 拒否フラグ
    A->>T: Adaptive Card で着信通知
    alt 拒否対象 または 非通知
        A->>C: 拒否理由アナウンス → 切断
    else 許可
        A->>C: 許可アナウンス → 通常の着信処理へ
    end
```

**フェイルオーバー設計**: 外部 API への通信前に必ず `Answer` して音声を流します。
これにより顧客情報 API や Power Automate の応答が遅延しても、キャリア側のタイムアウトによる
呼の CANCEL を防ぎます。API 照会が失敗した場合は「許可」を既定値として通話を継続します。

### セットアップ

```bash
# CTI API
cd services/alps/var_www_html/cti_apis
cp config.example.php config.php
chmod 640 config.php && chown root:apache config.php

# AGI スクリプト
cd services/alps/agi-bin
cp alps_config.example.py alps_config.py
chmod 640 alps_config.py && chown root:asterisk alps_config.py
chmod 755 alps.py
```

AMI は localhost からのみ接続できる専用ユーザーを作成してください。
Apache 実行ユーザーは `asterisk` グループへ追加が必要です（留守電・録音の読み取り）。

```bash
sudo usermod -aG asterisk apache      # Debian 系は www-data
sudo systemctl restart httpd          # Debian 系は apache2

python3 -m venv /opt/my-agi-venv
/opt/my-agi-venv/bin/pip install requests pyst2
```

詳細な設定値は **[docs/CONFIGURATION.md](docs/CONFIGURATION.md)** を参照してください。

---

## Teams Bot（services/teams-bot/）

Cloudflare のオレンジ雲 → 開放済み経路 → Dokploy / Traefik → Bot コンテナの構成です。
公開 HTTPS の `/api/messages` を Microsoft 側へ登録し、SDK の JWT 検証と
Teams テナント ID の照合を行います。認証情報が空のまま本番起動することはできません。

`ping` / `help` / テキスト応答のほか、任意設定の `契約検索 キーワード` に対応します。
検索は個人チャットだけで、本人の OAuth トークンと既存の業務 API の認証・RBAC を使用します。
既存の ALPS / Power Automate 通知、業務 API、DB、RBAC 自体は変更していません。
Dockerfile、Teams アプリマニフェスト、アイコン、ヘルスチェックを含みます。
GitHub Actions では Teams アプリパッケージの生成・検証と、成果物の保存までを行います。
組織内カタログへの自動公開は無効にしており、生成した ZIP を管理者が Teams 管理センターへ手動アップロードします。
Bot サーバーの Docker / Dokploy 配備とは別工程です。
登録・配備の手順は **[services/teams-bot/README.md](services/teams-bot/README.md)** を参照してください。

---

## 設定値

すべてのコンポーネントの設定値は **[docs/CONFIGURATION.md](docs/CONFIGURATION.md)** に
まとめています。本番導入前のチェックリストも同ドキュメントに記載しています。

実値を書き込むファイルはすべて `.gitignore` 済みで、リポジトリにはテンプレートのみを収録しています。

| コンポーネント | テンプレート | 実ファイル（Git 管理外） |
| --- | --- | --- |
| 業務アプリ | `app/.env.sample` | `app/.env` |
| ALPS CTI API | `services/alps/var_www_html/cti_apis/config.example.php` | `config.php` |
| ALPS AGI | `services/alps/agi-bin/alps_config.example.py` | `alps_config.py` |
| Teams Bot | `services/teams-bot/.env.example` | `services/teams-bot/.env` または Dokploy の環境変数 |

---

## セキュリティ上の注意

- **API は必ず HTTPS 経由で公開してください。** API キーが平文で流れます。
- **`SENSITIVE_ENC_KEY` は本番で必ず設定してください。** 未設定だと開発用の既定鍵に
  フォールバックし、口座・カード番号の暗号化が実質無効になります。
- **`AUTH_MODE=dev` は認証を行いません。** 検証環境以外では必ず `entra` にしてください。
- **AMI は localhost 限定にしてください。** AMI は任意の発信・通話操作が可能な強力な権限を持ちます。
- **Power Automate の Webhook URL は認証情報です。** 末尾の `sig=` が署名を兼ねているため、
  URL を知っている人は誰でもフローを起動できます。
- 資格情報が漏洩した可能性がある場合は、API キー・AMI シークレット・暗号化キーを
  速やかにローテーションしてください。

---

## 動作環境

| 対象 | 要件 |
| --- | --- |
| 業務アプリ | Docker / Docker Compose、PostgreSQL 14 以降 |
| ALPS | FreePBX 15 以降 / Asterisk 16 以降、PHP 7.4 以降（`db` モード時は `pdo_mysql` 必須）、Python 3.8 以降（`requests`・`pyst2`） |
| Teams Bot | Node.js 24 / Docker / Dokploy、公開 HTTPS、Bot 専用 Entra アプリと Microsoft 側の Bot 接続登録 |
