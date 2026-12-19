# MOUNTAIN 設定値リファレンス

MOUNTAIN 配下の各コンポーネントで使用する設定値を一覧化したものです。

> **資格情報の取り扱い**
> 実際の値を書き込むファイル（`.env` / `config.php` / `alps_config.py`）はすべて
> `.gitignore` 済みです。リポジトリにはテンプレート（`*.sample` / `*.example.*`）のみを
> 収録しています。実値は Vault などで別管理してください。

## 目次

- [MOUNTAIN アプリ（app/）](#mountain-アプリapp)
  - [データベース / CORS](#データベース--cors)
  - [認証（Entra ID）](#認証entra-id)
  - [Brew（サインイン復旧サポート）](#brewサインイン復旧サポート)
  - [Active Directory ユーザー管理](#active-directory-ユーザー管理)
  - [SIP / WebRTC ソフトフォン](#sip--webrtc-ソフトフォン)
  - [capis 連携（FreePBX 自作 API）](#capis-連携freepbx-自作-api)
  - [CTI ドライバ](#cti-ドライバ)
  - [機微情報の暗号化](#機微情報の暗号化)
  - [入力補助（外部公開 API）](#入力補助外部公開-api)
  - [モックデータ自動初期化（DF 専用）](#モックデータ自動初期化df-専用)
  - [土台データの自動セットアップ](#土台データの自動セットアップ)
  - [Docker Compose 用](#docker-compose-用)
- [ALPS（services/alps/）](#alpsservicesalps)
  - [CTI API 設定（config.php）](#cti-api-設定configphp)
  - [AGI スクリプト設定（alps_config.py）](#agi-スクリプト設定alps_configpy)
- [Teams Bot（services/teams-bot/）](#teams-botservicesteams-bot)
- [環境ごとの設定方針](#環境ごとの設定方針)

---

## MOUNTAIN アプリ（app/）

バックエンドは pydantic-settings を使用し、`app/backend/app/config.py` で定義されています。
環境変数名は**設定名の大文字**です（例: `auth_mode` → `AUTH_MODE`）。
`app/.env.sample` をコピーして `.env` を作成してください。

### データベース / CORS

| 環境変数 | 既定値 | 説明 |
| --- | --- | --- |
| `DATABASE_URL` | Compose の `db:5432/mountain` | 接続先 PostgreSQL。Compose 既定のまま使う場合は設定不要 |
| `POSTGRES_USER` | `mountain` | DB ユーザー。**本番では必ず変更** |
| `POSTGRES_PASSWORD` | `mountain` | DB パスワード。**本番では必ず変更** |
| `POSTGRES_DB` | `mountain` | データベース名 |
| `CORS_ORIGINS` | `*` | 許可オリジン（カンマ区切り）。本番はリバースプロキシ同一オリジンのため制限する |

### 認証（Entra ID）

| 環境変数 | 既定値 | 説明 |
| --- | --- | --- |
| `AUTH_MODE` | `dev` | `entra` = 本番（トークン検証あり） / `dev` = 検証なしで既定ユーザーとして動作 |
| `ENTRA_TENANT_ID` | 空 | Entra テナント ID |
| `ENTRA_API_CLIENT_ID` | 空 | API アプリのクライアント ID。トークンの `aud` を検証する |
| `ENTRA_SPA_CLIENT_ID` | 空 | フロント（SPA）のクライアント ID。ブラウザの MSAL が使用 |
| `ENTRA_API_SCOPE` | 空 | API スコープ。未設定なら `api://<ENTRA_API_CLIENT_ID>/access_as_user` |
| `ENTRA_GROUP_USERS` | 空 | ログインを許可する M365 グループ。空なら制限なし |
| `ENTRA_GROUP_ADMINS` | 空 | 管理操作を許可するグループ（`is_admin` 判定に使用） |
| `ENTRA_ADMIN_UPNS` | 空 | 管理者扱いにする UPN のカンマ区切り。グループを使わない構成向け |
| `ENTRA_AUTO_PROVISION` | `True` | 初回サインイン時に未登録ユーザーを自動登録するか |
| `DEV_USER_ID` | `00000000-...-000000000001` | `dev` モードで操作者として扱う既定ユーザー |

> `AUTH_MODE=dev` は**認証を行いません**。検証環境以外では必ず `entra` にしてください。

### Active Directory ユーザー管理

AD 連携は **通常のログイン後の機能**です。権限は次のように分離します。

| 利用者 | 許可する操作 |
|---|---|
| 有効な MOUNTAIN Entra 利用者 | 現在のパスワードを使った本人の AD パスワード変更と、その操作履歴 |
| `directory_operator` ロールを持つ操作担当 | `/directory` の検索、他者の属性・名前・移動・サーバー生成パスワード再設定、承認申請 |
| 既存 MOUNTAIN 管理者 | セキュリティ記述子変更の最新データ確認・承認して実行・却下、申請履歴 |

管理者判定は従来の管理グループ・管理者 UPN・`admin` ロールです。
**管理者だけでは操作担当を兼任しません。** 検索や通常の編集にも明示的な `directory_operator` が必要です。
操作担当の割り当ては既存の Entra グループとロールの対応表で行い、環境ごとにグループを確認します。
実グループ ID をソースへ埋め込んだり、全管理者へ自動付与したりしません。
未ログイン、無効な利用者、`AUTH_MODE=dev` からは利用できません。
同一テナント・`access_as_user` スコープを持つ委任ユーザートークンが必須で、
アプリケーショントークンや ID トークンでは操作できません。
利用者の自動登録とグループに対応するロールの同期は、通常の MOUNTAIN ログインと同じ規則に従います。
「既存の管理者判定」は事前登録済みレコードだけを許可する独自の登録承認条件ではありません。
自動登録されても一般利用者に操作担当・承認権限は付きません。グループ由来のロールは
各要求の検証済みグループクレームとロール対応表に基づいて付け直し、対応がなくなったロールを引き継ぎません。

```text
利用者のブラウザ → MOUNTAIN API → HTTPS（相互 TLS）→ Windows 連携サービス → LDAPS → AD
```

Windows サービスはドメイン参加済みメンバーサーバーで gMSA として動作し、
設定した DC・管理対象 DN と、AD 側で委任したユーザー操作権限だけを使用します。
MOUNTAIN は gMSA の資格情報を保持せず、Graph 経由でオンプレミス属性を更新しません。
本人特定は検証済み Entra `tid` / `oid` から、既存サーバーアプリの `User.Read.All` と
`ENTRA_API_CLIENT_ID` / `ENTRA_API_CLIENT_SECRET` を利用して Graph の
`onPremisesSecurityIdentifier` を取得し、Windows 側で実際の `objectSid` と完全一致させます。
API 側も `objectSid` 属性が重複せず、SID 型・書き込み不可・値ありであり、唯一の値が Graph の正規 SID と一致することを検証します。
クラウド専用・無効・別ドメイン・範囲外・曖昧・不一致は拒否します。
UPN・メールアドレス・`sidHistory`・ブラウザ指定のユーザー ID/SID にフォールバックしません。
既存の Graph 読み取り権限と通常ログインのグループ取得を再利用し、新しいアプリや書き込み権限は不要です。
Brew の公開申請・TAP 発行・専用承認グループとは独立した機能です。
有効化前に操作担当・承認者の割り当て、本人 SID 対応、AD の委任範囲を確認してください。

| 環境変数 | 既定値 | 説明 |
|---|---|---|
| `DIRECTORY_ADMIN_ENABLED` | `False` | AD 更新機能の明示的な有効化 |
| `DIRECTORY_PUBLIC_ORIGIN` | 空 | 管理画面の HTTPS オリジン。パス・末尾の `/` は含めない |
| `DIRECTORY_AGENT_URL` | 空 | Windows 連携サービスの HTTPS オリジン。例 `https://directory-agent.example.com:7443`。パス・ユーザー情報・クエリは指定不可 |
| `DIRECTORY_AGENT_CA_FILE` | `/run/mountain-directory/ca.crt`（Compose） | サービス証明書を検証する CA 証明書のコンテナ内絶対パス |
| `DIRECTORY_AGENT_CLIENT_CERT_FILE` | `/run/mountain-directory/client.crt`（Compose） | クライアント認証用証明書と必要な中間証明書 |
| `DIRECTORY_AGENT_CLIENT_KEY_FILE` | `/run/mountain-directory/client.key`（Compose） | 上記証明書の秘密鍵。API の実行ユーザーだけに読み取りを許可 |
| `DIRECTORY_AGENT_TIMEOUT_SECONDS` | `60` | 1 ワークフロー全体で共有する待機予算。5～120 秒。接続は残り時間と 5 秒の短い方 |
| `DIRECTORY_CERTS_DIR` | `./directory-certs` | Compose ホスト側の証明書専用ディレクトリ。API に読み取り専用マウント |
| `DIRECTORY_SECRET_KEY` | 空 | 独立した暗号化キー。ランダムな 32 バイトを URL-safe Base64（パディング付き）で表現。Brew のキーと共用不可 |
| `DIRECTORY_APPROVAL_TTL_SECONDS` | `86400` | 未実行申請の期限。300～604800 秒 |
| `DIRECTORY_REVIEW_TTL_SECONDS` | `300` | 本人に結び付いた最新レビューの期限。30～300 秒。申請期限を超えない |
| `DIRECTORY_PASSWORD_REVEAL_TTL_SECONDS` | `900` | 生成から一度だけ開示できる期限。60～900 秒 |

Python を直接起動する場合、証明書パスの既定値は空です。すべて絶対パスで指定してください。
証明書の有効期限・ホスト名・信頼チェーンの検証を無効化する設定はありません。
接続先からのリダイレクトや環境変数の HTTP プロキシへの転送も行いません。
ブラウザの待機上限は 150 秒、同梱 nginx の `/api/directory/` の待機上限は 135 秒です。
API は単調時計による 1 つの期限を共有し、Graph トークンのロック待ち・取得、本人 SID 照合、
プレビュー、Windows 更新を順番に実行しても各段階に新しい 120 秒を与えません。
HTTP 接続・応答本文の受信にも残り時間を適用し、少量ずつ届く応答でも期限を延長しません。
読み取り専用のプレビュー POST は更新扱いにしません。
更新呼び出し前に期限切れになった場合、この要求では未送信であることを返します
（実行予約前は HTTP 409、予約後は `failed` / `write_not_submitted`）。
生成パスワードの予約後でも未送信が確定すれば暗号文を消去します。
一度でも更新を呼び出した可能性がある場合は `unknown` と元の操作 ID を維持し、
後の照会が期限切れになっても未送信へ変更しません。自動再送はありません。
前段のリバースプロキシもこの API の待機時間を 135 秒以上にし、更新要求の再送を無効にしてください。
Windows 側の取得・接続予算と LDAP 更新のタイムアウトが API の待機時間に収まるよう設定します。
途中で切断されても「未実行」とは判断せず、元の操作 ID で履歴を確認します。

**導入順序**

1. [Windows 連携サービスの手順](../services/directory-agent/README.md)に従い、
   ドメイン参加、gMSA、対象ユーザーへの AD 権限委任、DC の LDAPS と証明書を構成します。
   Domain Admin としてサービスを実行しないでください。管理対象外での書き込みは AD ACL でも拒否させます。
   実際の構造クラス・補助クラス、DACL の保護状態、直接・継承 ACE と gMSA の実効権限を事前に棚卸しします。
   `adminCount=1` だけでは現在の DACL 保護状態を、OU に直接 ACE がないことだけでは実効権限の不存在を判断できません。
   AD の継承対象は構造クラスと付加された補助クラスの GUID であり、全祖先クラスではありません
   （[Microsoft の ObjectTypes の説明](https://learn.microsoft.com/en-us/windows/win32/api/securitybaseapi/nf-securitybaseapi-createprivateobjectsecuritywithmultipleinheritance)）。
   `user` の継承対象 GUID だけからコンピューターへの適用を推測せず、別途承認された委任の後にも、棚卸しした全コンピューターの実効 ACE を再検証してください。
2. Windows 側で HTTPS サーバー証明書、信頼するクライアント CA、許可するクライアント証明書の
   SHA-256 フィンガープリント、保護された操作履歴保存先を構成します。
   接続元を MOUNTAIN API ホストに限定し、Windows サービスを公開インターネットへ公開しません。
3. MOUNTAIN の証明書専用ディレクトリへ `ca.crt`・`client.crt`・`client.key` を安全に配置します。
   秘密鍵や本番設定を Git・チャット・ビルドコンテキストへコピーしないでください。
4. `AUTH_MODE=entra`、既存の認証設定、上記連携先・公開オリジンを設定します。
   専用暗号化キーを秘密管理領域で生成・保管し、`directory_operator` と確認済み Entra グループを対応付けます。
   汎用ロール・権限メタデータは新規 DB の baseline にも含まれます。
   `app.directory.schema.ensure_directory_schema(engine)` で
   4 個の専用テーブルとそのメタデータを追加できます。これは別途承認された配備手順で実施し、
   グループ対応表や利用者への割り当ては自動作成しません。
   `DIRECTORY_ADMIN_ENABLED=True` にするまでは AD の読み書きも起動時の専用スキーマ追加も行いません。
5. 予約照合に対応する API・画面・Windows 連携サービス（内部プロトコル v3）をそろえ、承認フロー・証明書・委任・ロールの前提を確認してから有効化します。
   有効で構成が正しい場合、API 起動時にも専用スキーマを冪等に追加します。DB の再作成・初期化は不要です。
   専用キーや保存領域を利用できない場合、AD 連携だけを拒否し、既存業務・Brew を有効化の代替手段にしません。
   証明書のローテーション時は新旧のクライアント証明書を Windows 側で一時的に併用して切り替えます。
6. 操作担当・承認管理者・一般利用者を区別してログインし、接続状態と権限境界を確認します。
   本番のパスワードや属性を変更する前に、委任範囲内の検証用ユーザーで確認してください。

**扱う属性と操作**

- 氏名・所属・役職・連絡先などの通常項目と、AD スキーマに登録された拡張属性を扱います。
  `allowedAttributesEffective` などから操作可能性を取得します。固定の項目リストだけではありません。
- 複数値、64 ビット整数、日時、DN、バイナリなどは型と制約を表示します。
  64 ビット整数はブラウザでも文字列のまま保持し、バイナリは Base64 で扱います。
  ただし境界メタデータ `range_lower` / `range_upper` は現行契約では JSON 数値です。
  Windows 側は AD の実際の境界だけを読み、未設定は null／省略のままとし、int64 の型固有の境界を補いません。
  AD の [rangeLower](https://learn.microsoft.com/en-us/windows/win32/adschema/a-rangelower) /
  [rangeUpper](https://learn.microsoft.com/en-us/windows/win32/adschema/a-rangeupper) は
  [Enumeration（System.Int32 / VT_I4）](https://learn.microsoft.com/en-us/windows/win32/adschema/s-enumeration) であり、通常の AD 境界メタデータはブラウザの安全な整数範囲内です。
  JavaScript の安全な整数範囲外の境界がある属性は、理由を表示して読み取り専用にします。境界を丸めて比較したり、黙って省略したりしません。
  シリアライザー検証用の int64 全域境界は合成例に明示した値であり、実際の AD スキーマや連携サービスの既定値を示しません。
  セキュリティ記述子は許可された部分だけを明示的に変更します。
- `unicodePwd` / `pwdLastSet` 等は専用のパスワード操作で扱い、属性変更・承認申請への混入を拒否します。
  パスワードや秘密属性の現在値はレスポンスに含めません。
- CN／DN は通常の属性変更ではなく、専用の名前変更・管理対象内への移動で扱います。
  ユーザーの新規作成・削除、グループ／OU／コンピューターの管理は対象外です。
  `memberOf` のような逆参照や `objectGUID` のようなシステム管理属性は直接変更できません。
- 属性変更時は AD の権限・制約が最終判断です。画面上の編集可表示は、書き込みの成功保証ではありません。

**セキュリティ記述子の永続承認**

ACL・所有者・カスタム属性を含む、実スキーマが `security_descriptor` のすべての変更が対象です。
通常属性との混在バッチ全体を承認対象にし、単なる `confirmed:true` や直接の属性更新では迂回できません。
申請時に Windows の読み取り専用プレビューで元の `dv1` を検証し、
正規化した変更・対象・影響部分の安定したベースラインを専用キーで暗号化保存します。
管理者が最新データをレビューし、元の変更・ベースラインが一致する場合だけ、本人専用の短命トークンを発行します。
変更済みの申請を新しい値へ自動で付け替えず、DC 間で `uSNChanged` を比較しません。
同じ影響データを再確認できた別 DC でのレビューは可能ですが、実行にはその明示的レビューの新しい証明が必要です。

**申請者自身の承認を許可します。** 承認はその場の「承認して実行」であり、別の後続実行段階はありません。
実行前に DB トランザクションでレビューを一度だけ消費し、元の操作 ID を確保してから Windows を呼びます。
`approval_context` は API だけが生成し、Windows でも実スキーマと承認コンテキストを検証します。
変更・期限切れ・却下・取消・実行済みの要求や別人のレビューは実行できません。
申請者の取消は実行前だけです。管理者は申請履歴、操作担当は自身の申請履歴を参照できます。
これ以外の属性変更・名前変更・移動・パスワード操作は通常の確認付き操作です。

所有者部分が編集可能でも、任意の SID を所有者に設定できる保証ではありません。
通常の `WRITE_OWNER` では、gMSA の実行トークンのユーザー、または所有者になれるグループの SID への所有権取得が基本です。
MOUNTAIN 管理者の承認によって承認者を偽装したり、AD の権限を追加したりすることはありません。
構造的に正しい所有者指定でも AD が拒否する場合は失敗として扱い、所有者の差し替え・権限昇格・ACL リセットによる迂回はしません。
`SeRestorePrivilege` や Domain Admin を使う回避策、AD オブジェクトの SACL・AdminSDHolder の変更は、この配備の承認範囲外です。

**本人変更と他者の生成パスワード再設定**

本人変更は現在・新規・新規確認を入力する実際の旧パスワード変更です。
空白の除去や Unicode 正規化を行わず完全一致を検証し、確認欄は Windows に送りません。
現在・変更後のパスワードは DB・履歴・ログに保存しません。
操作担当であっても、自分への管理者リセットで旧パスワード確認を迂回できません。

他者の再設定はサーバーが暗号学的乱数からパスワードを生成し、次回ログオン時変更を必須とします。
担当者入力のパスワード、本人への開示、メール送信には対応しません。
生成値は Windows 呼び出しより前に暗号化して保存し、確定成功後、
**開始した Entra 本人かつ現在も操作担当である利用者だけ**に確認付き POST で一度だけ開示します。
原子的に消費してから応答するため、応答を失っても再表示できません。安全な別経路で対象者へ伝えてください。
失敗・期限切れ・消費後は暗号文を削除し、未確定の結果では開示しません。
DB と専用キーのバックアップを別々に保護してください。キーを失うと申請・未開示値を復号できません。
起動のたびにキーを生成・変更したり、Brew のキーを流用・更新したりしないでください。

**失敗・競合・操作履歴**

取得したレコードの `version` は署名付きの不透明な確認情報です。`expected_version` にそのまま渡し、
クライアントで数値化・再生成・別 DC への流用をしないでください。単一 DC の構成でも数値だけの旧形式は拒否します。
署名は対象ユーザー・取得元 DC・ドメイン・DC の復元識別情報・接続世代・期限などを結び付けます。
`uSNChanged` は同じ DC 上だけで照合します。DC 切替、サービス再起動、期限切れ、競合時は
HTTP 409 により更新を拒否し、レコードの再取得と変更内容の再確認を求めます。
この事前照合は、他の AD 管理ツールを含めた分散ロックではありません。
通常の属性変更は 1 回の LDAP Modify にまとめ、変更対象外の属性を置換しません。
名前変更・パスワード再設定は別の操作です。

各変更には操作 ID を付け、API と Windows 側で実行前に永続記録します。
通常の操作・監査履歴は操作者・対象・属性名・更新先 DC・時刻・結果で、属性値やパスワードは記録しません。
承認用の提案値・理由は別の暗号化レコードであり、レビュー・実行・一度の開示を監査イベントへ記録します。
旧履歴の DC は未記録として表示します。
ネットワーク断・タイムアウトでは AD 側で変更済みの可能性があるため、**自動再送・自動ロールバックしません**。
`/api/directory/operations/{operation_id}` で状態を照会し、未確定の場合は AD の状態を確認します。
本人の変更は `/api/directory/self/operations/{operation_id}` で本人・操作種類・再確認した対象を照合します。
使用済みの本人変更 POST は 409 で拒否し、パスワードの再送ではなく元の履歴を取得します。
生成再設定の同一要求を照会しても新しいパスワードや Windows 更新を作りません。
HTTP 200 でも `Operation.status=unknown` は成功ではありません。
履歴の 404 も「絶対に実行されていない」という保証ではありません。
すべての DC に接続できない場合も、Windows 連携サービスとその操作履歴 DB が利用できれば、
画面の「DC 接続なしで操作履歴を確認」から履歴・操作 ID を照会できます。
`DIRECTORY_ADMIN_ENABLED=False` の間も、既存の専用テーブルと `DIRECTORY_SECRET_KEY` が利用できれば、
権限のある利用者は API に保存済みの申請履歴・操作履歴を参照できます。
履歴の取得自体は Directory 専用テーブルの読み取りだけで、スキーマ追加・期限掃除・Graph による本人照合・Windows への照会を行いません。
通常のログイン時の利用者登録・ロール同期は従来どおりです。
Entra のグループクレーム省略（overage）時の通常の所属確認も省略しません。
この認証用 Graph 照会は対象ユーザーの SID 照合とは別で、所属の失効や確認失敗を保存済みロールで回避しません。
申請の状態・期限は保存済みの値を返し、未確定の処理を成功・未実行に読み替えません。
Windows だけに残る旧操作履歴は有効化後に照会します。履歴の続き位置は閲覧者・対象に結び付き、
有効・無効を切り替えた場合は先頭から再取得してください。
無効時は本人・ユーザー情報の取得、レビュー、承認・実行、却下・取消、パスワード開示を含むすべての POST を拒否します。
保存領域やキーが未構成の初回導入では、空の履歴で成功したように見せず 503 を返します。
`failed` / `write_not_submitted` は更新先の切替などによる送信前の中止です。
`pending` / `unknown` は未確定のまま扱い、別 DC への再送や成功への読み替えをしません。
変更要求は 2 MiB、1 回の属性変更は最大 200 属性です。大きい要求は明示的に拒否します。
取得結果の JSON は最大 8 MiB です。大きい結果を黙って切り詰めて編集に使用することはありません。
`nTSecurityDescriptor` は許可された構成要素の部分変更に対応しますが、
カスタムのセキュリティ記述子属性は全体置換のみです。

ユーザー検索の継続は Windows サービスが元の LDAP 接続を保持して処理します。
検索セッションは最大 32、保持期限は 15 分です。完了・エラー・終了時に接続を閉じます。
DC 切替・接続断・再起動・期限切れの場合は最初から再検索してください。
LDAP Cookie を別接続・別 DC で再利用しません。画面は接続先変更を検出すると検索キャッシュを破棄し、
選択中のユーザーの編集を無効化します。レコードを再読み込みしてから変更内容を再確認してください。

**メイン・予備 DC の自動切替**

Windows 側に優先順の `DomainControllerFqdns` と、同じドメインであることを検証する
`ExpectedDomainGuid` を設定します。具体例・各タイムアウト・gMSA／証明書の手順は
[Windows 連携サービスの構成](../services/directory-agent/README.md)を参照してください。

Windows 側の主な既定値は次のとおりです。これらは `appsettings.Local.json` 内の設定であり、
MOUNTAIN の `.env` に設定する値ではありません。

| Windows 側設定 | 既定値・指定方法 |
|---|---|
| `DomainControllerFqdns` | 優先順の実 FQDN を 1～8 件。重複不可 |
| `ExpectedDomainGuid` | ドメインオブジェクトの `objectGUID`。複数 DC では必須。Entra テナント ID や KDS キー ID とは別 |
| `ConnectTimeoutSeconds` | `3` 秒 |
| `LdapTimeoutSeconds` | `5` 秒 |
| `ReadBudgetSeconds` | `25` 秒 |
| `CandidateBudgetSeconds` | `10` 秒 |
| `CandidateCooldownSeconds` | `30` 秒 |
| `SnapshotLifetimeSeconds` | `300` 秒。取得から期限を超えた場合は再取得・再確認が必要 |

旧設定 `DomainControllerFqdn` は単一 DC 用としてのみ利用でき、新しい配列と同時指定はできません。
DC 候補には同一ドメインの書き込み可能な DC の実 FQDN を指定し、全候補の LDAPS・証明書・
委任権限・管理対象 OU・AD 複製を事前確認します。RODC や別ドメイン、GC の専用ポートは更新先にしません。

読み取り時の接続障害では正常な候補へ切り替えます。取得途中のデータは混ぜず、最初から取得します。
予備 DC が正常な間は維持し、復旧したメインへ毎回自動で戻る動作はしません。
権限不足・入力制約・競合を回避する目的で別 DC に書き込むこともありません。
切替前のレコードからは更新できず、切替後の再取得・再確認が必須です。
送信済みまたは送信有無が不明な更新は、予備 DC にも自動再送しません。

予備 DC のデータには複製遅延があり得ます。成功履歴は記録された DC が受け付けたことを示すだけで、
全 DC の複製完了を示しません。`repadmin` 等で複製の正常性を別途監視してください。
これは **1 台の Windows 連携サービス配下の複数 DC 対応**です。Windows サービス自体の
クラスタ化・負荷分散・SQLite 操作履歴の共有には対応しません。
切替のために操作履歴 DB や署名鍵を削除・再生成しないでください。
OS のネイティブ LDAP 呼び出しは、呼び出し元の待機期限を超えて完了する場合があります。
サービスは期限切れ処理・接続の残存数を制限し、上限時には明示的に要求を拒否します。
待機期限超過を「AD で未実行」と判断したり、更新を別 DC に再送したりしないでください。

初回導入・更新では Windows サービス、MOUNTAIN API、フロントエンドを同じ版にそろえます。
Windows の `protocol_version=3` との完全一致が必須です。欠落・旧版・未対応の将来版は送信前に更新を拒否し、
旧版の数値バージョンとも互換性がないため、更新中は AD 管理を無効化し、
更新後は開いたままの管理画面を再読み込みしてください。本番の別機能を上書きせず、AD 関連部分を反映します。

内部の URL は引き続き `/v1` です。API は操作ごとにブラウザーから受け取らないランダムな UUIDv4
`submission_id` を作り、変更しない予約・生成済み仮パスワードの暗号文とともに、送信より先に保存します。
承認対象では申請時の予約を維持し、レビュー消費と実行権の確保を送信前に行います。
Windows はこの値を非公開の要求 HMAC と操作履歴に結び付け、POST 応答・履歴 GET に保存済みの値だけを返します。
API は操作 ID・本人・対象・種類・承認情報に加え、この予約値の一致を全種類の更新で検証します。
予約値・結果の照合用列は公開 API に含めず、本人の現在／新パスワードに由来する値も API の DB に保存しません。

既存 PostgreSQL テーブルには予約値・送信開始時刻・結果予約値・結果の出所の列と非 NULL 予約値の一意索引を追加します。
旧行には値を補充しません。旧履歴は記録として参照できますが、新しい要求の成功確認・旧承認の実行・仮パスワードの開示には使えません。
保存済みの成功という文字列だけでも開示できません。無効時の履歴 GET は移行を実行せず、必要なスキーマが未整備なら明示的に利用不可になります。
開示時は結果行をトランザクション内でロックし、予約・実行者・対象・成功結果の照合から暗号文の一度限りの消費まで、同じ確定結果を保持します。
操作 ID／予約値の衝突が唯一の送信試行に対する確定的な送信前拒否として届いた場合は「未送信」です。
応答が失われた場合や照会結果の予約値が欠落・不一致・未検出の場合は、実行されていないとは断定せず「結果不明」を維持します。
再送・予約値の差し替え・仮パスワードの再生成・消費済みレビューの再開は行いません。

接続先 DC への保存・他の DC への複製・Entra ID への同期は別です。この機能は Connect Sync／Cloud Sync の周期や
パスワード同期設定を変更せず、5 分以内の Entra 反映を保証しません。

### Brew（サインイン復旧サポート）

Vodka の Brew の申請・承認フローを MOUNTAIN に移した機能です。
通常のパスワードを直接再設定するのではなく、Entra の **Temporary Access Pass（TAP）** を
単回使用で発行し、サインインと認証方法の再登録を支援します。

**アクセスは MOUNTAIN の RBAC から独立しています。**

| 画面 | アクセス条件 |
|---|---|
| `/brew` | ログイン不要。申請時に UPN・姓・名を照合し、Brew 利用対象グループと有効な Entra アカウントであることを確認 |
| `/brew/approvals` | Entra ID のサインインと Brew 承認グループ所属のみ。MOUNTAIN の利用権限・管理者権限・利用者レコードは不要 |

申請者は登録済みのメールアドレス／電話番号に届く確認コードを入力します。
新しい宛先の自由入力はできません。承認後の TAP は本人確認したブラウザの Cookie に紐づけて
表示し、申請番号だけでは取得できません。申請・承認・暗号化した TAP は PostgreSQL に保存し、
SharePoint は使用しません。

| 環境変数 | 既定値 | 説明 |
|---|---|---|
| `BREW_ENABLED` | `False` | 明示的に有効化するまで API は利用不可 |
| `BREW_ALLOW_SHARED_AUTH_APP` | `False` | SPA と API が同じアプリの場合、そのアプリを Brew でも共用することを明示的に許可。Graph・SPA・API のクライアント ID がすべて一致する場合のみ共用可能 |
| `BREW_PUBLIC_ORIGIN` | 空 | 公開画面の HTTPS オリジン（例 `https://mountain.example.com`）。パスを含めず、ブラウザのアクセス元と一致させる |
| `BREW_GRAPH_CLIENT_ID` | 空 | Graph アプリケーション権限を付与するサーバー専用アプリのクライアント ID |
| `BREW_GRAPH_CLIENT_SECRET` | 空 | 上記アプリのシークレット。SPA に渡さない |
| `BREW_SECRET_KEY` | 空 | Brew 専用の暗号化・検証用秘密鍵。ランダムな 32 バイトを URL-safe Base64 で表現（末尾の `=` を含む）。Vault 管理し、変更時は既存セッション・暗号化データが利用不可になる点に注意 |
| `BREW_IDENTITY_GROUP_ID` | 空 | TAP の発行対象者の Entra グループ。MOUNTAIN の利用者グループとは独立 |
| `BREW_APPROVER_GROUP_ID` | 空 | Brew 承認担当者の Entra グループ。MOUNTAIN 管理者にも自動的には承認権限を与えない |
| `BREW_MAIL_FROM` | 空 | 確認コードと申請／発行通知を送るメールボックスの UPN または ID |
| `BREW_TAP_MINUTES` | `10` | TAP の有効期間（分）。Entra の TAP ポリシーの範囲内に設定 |
| `BREW_FREEPBX_API_URL` | 空 | 電話通知を使う場合の `brew_tap_api.php` の HTTPS URL |
| `BREW_FREEPBX_API_KEY` | 空 | ALPS 側 `BREW_TAP_API_SECRET_KEY` と一致させる |
| `BREW_FREEPBX_PREFIX` | 空 | 電話番号の前に付ける PBX の外線プレフィックス |
| `BREW_FREEPBX_DEFAULT_CALLER_ID` | `Brew` | 確認コードの音声通知の発信者表示 |
| `BREW_FREEPBX_VERIFY_TLS` | `True` | PBX の TLS 証明書を検証する。本番では有効にする |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | Uvicorn が転送ヘッダーを信頼するプロキシの IP/CIDR（カンマ区切り）。実際の nginx／前段プロキシだけを指定する |

**導入手順**

秘密鍵は例えば `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`
で生成できます。出力を安全に保管し、ログ・Git・フロントエンドには含めないでください。

1. `AUTH_MODE=entra` と既存の `ENTRA_TENANT_ID`・API／SPA クライアント ID・API スコープを設定します。
   Brew 承認担当者も SPA/API の Enterprise Application にサインインできるよう割り当ててください。
   MOUNTAIN の利用者グループには追加する必要はありません。
   通常はサーバー専用の Graph アプリを使います。既存の SPA/API 共通アプリを共用する場合は、
   `BREW_ALLOW_SHARED_AUTH_APP=True` とし、`BREW_GRAPH_CLIENT_ID` に同じ ID を設定します。
   共用アプリには TAP 発行などのアプリケーション権限が追加されるため、影響範囲を承認したうえで使用してください。
   共用しても `BREW_GRAPH_CLIENT_SECRET` はサーバー内だけで管理し、公開設定・フロントエンドに渡してはいけません。
   承認 API の委任スコープ・専用グループ・自己承認禁止は共用時も維持されます。
2. 利用対象者と承認担当者をそれぞれの Brew グループに登録します。
   承認用 API のトークンには委任スコープ `access_as_user` が必要です。
   Entra の認証方法ポリシーで対象ユーザーの TAP と単回使用を有効化します。
3. Brew が使う Graph アプリに `User.Read.All`、`GroupMember.Read.All`、
   **`UserAuthMethod-TAP.ReadWrite.All`** のアプリケーション権限を付与し、
   管理者の同意を行います。TAP に限定した専用権限を推奨します。
   すべての認証方法を変更できる `UserAuthenticationMethod.ReadWrite.All` を
   Brew の通常の構成で追加する必要はありません。
   [Microsoft Graph の TAP 発行 API](https://learn.microsoft.com/graph/api/authentication-post-temporaryaccesspassmethods?view=graph-rest-1.0)
   を参照してください。**共用アプリの既存の業務・カレンダー用の委任権限は変更しません。**

   メール送信は Entra の Graph アプリケーション権限 `Mail.Send` ではなく、
   **Exchange Online Application RBAC の `Application Mail.Send`** を使用します。
   Exchange に対象アプリのサービスプリンシパルを登録し、`BREW_MAIL_FROM` の送信元メールボックス
   **1 件だけ**に一致する受信者スコープを作成して、そのスコープでロールを割り当てます。
   スコープはメールアドレスの広いパターンではなく、対象メールボックスの不変な
   `ExternalDirectoryObjectId` による完全一致などで指定します。
   手順は [Exchange Online の Application RBAC](https://learn.microsoft.com/exchange/permissions-exo/application-rbac)
   を参照してください。

   **Entra の権限と Exchange Application RBAC の権限は加算されます。**
   スコープなしの Entra Graph アプリケーション権限 `Mail.Send` と上記のスコープ付き RBAC を
   併用しても、既存の広い送信権限は制限されません。送信元限定の構成では、スコープなしの
   `Mail.Send` を付与しないでください。共用アプリに既に存在する場合は、他の機能への影響を確認し、
   管理者の明示的な承認のもとで権限を見直すか、Brew 用アプリを分離します。
   `Test-ServicePrincipalAuthorization` で送信元が許可され、対象外メールボックスが
   スコープ外であることを確認します。このテストは Entra 側の追加権限を検証しないため、
   スコープなしの `Mail.Send` や他の広い送信許可が残っていないことも別途確認してください。
4. Brew 設定値を用意して `BREW_ENABLED=True` にし、API を再起動します。
   既存 DB ボリュームでも起動時に Brew の専用テーブルを冪等に作成します。
   DB 接続ユーザーにはテーブル作成・変更（CREATE / ALTER）権限が必要です。
   業務の初期データ投入とは独立しています。
5. リバースプロキシ／Entra Application Proxy の手前で `/brew` と公開の `/api/brew/*`
   に事前サインインを要求しない構成にします。**業務 API や承認 API の認証は外さないでください。**
   Cookie は Secure・HttpOnly・SameSite=Strict で、書き込み時はオリジンと専用ヘッダーを検証します。
   HTTPS が必須です。`FORWARDED_ALLOW_IPS` に実際の nginx／前段プロキシの IP/CIDR を設定し、
   インターネットから API コンテナへの直接接続を許可しないでください。`*` は指定しません。
   この設定がないと nginx の IP を全申請者が共有し、IP 単位の回数制限に達しやすくなります。
6. 電話通知を使う場合は既存 ALPS の Brew API と dialplan を設定します。
   電話で読み上げるのは **6 桁の本人確認コードだけ**です。英数字の TAP はブラウザで受け取ります。

**運用・移行上の注意**

- 本人確認セッションは 15 分、OTP は最長 10 分（セッションの残り時間を上限）、
  OTP 誤入力は 1 申請につき最大 5 回、送信は 1 申請につき最大 3 回です。
  再送信は最低 60 秒あけてください。承認申請は開始から 24 時間以内に処理してください。
- 最初の試行から 1 時間の永続的な回数制限も適用します。IP 単位は開始 20・送信 10・
  コード照合 30・セッション終了 30 回、アカウント単位は開始 5・送信 5・コード照合 10 回です。
  Cookie の削除や API の再起動でもこれらの制限は解除されません。
- 誤入力上限では **Brew の申請だけをロック**します。旧 Brew のような Entra アカウントの
  自動停止・グループからの自動除外は行いません。身に覚えのない通知は IT 管理者に連絡し、
  アカウント停止やセッション失効は管理者が判断してください。旧 Vodka のアカウント保護リンクも移行しません。
- 承認者は自己承認できません。発行結果が不明な通信障害などでは再発行せず、
  Entra 上の TAP と監査記録を管理者が確認してください。
- 期限切れの確認コード・TAP・送信先一覧は削除します。監査用には最小限の申請者情報
  （Entra ID・UPN・表示名）を暗号化して保持し、マスクした確認先・承認／却下結果・理由・
  担当者・判断日時も残します。承認画面は対応待ちを古い順に優先し、履歴を含めて最大 100 件を表示します。
- 申請番号や承認一覧に TAP は含めません。ブラウザの Cookie を消すと元の申請を受け取れなくなるため、
  申請後は同じブラウザを使用してください。「最初の画面に戻る」はセッションの終了であり、承認済み TAP の失効操作ではありません。
- 旧 SharePoint の申請履歴・保留中申請を自動移行する機能はありません。切り替え前に旧申請を処理するか、
  対象者に MOUNTAIN からの再申請を案内してください。Vodka 側の旧機能の停止は別途行ってください。

### SIP / WebRTC ソフトフォン

ブラウザ内ソフトフォンから PBX へ接続するための設定です。

| 環境変数 | 既定値 | 説明 |
| --- | --- | --- |
| `SIP_WSS_URL` | 空 | 交換機の WebSocket。例: `wss://sbc.intra.example.com:6968/ws` |
| `SIP_REALM` | 空 | SIP ドメイン（realm）。例: `sbc.intra.example.com` |
| `SIP_STUN` | `stun:stun.l.google.com:19302` | NAT 越え用 STUN サーバー |
| `SIP_OUTBOUND_PREFIXES` | 空 | 外線発信プレフィックス。`9101:026-...,9102:026-...` 形式 |

### capis 連携（FreePBX 自作 API）

在席・留守電・録音・内線照会のために、ALPS の CTI API を呼び出します。

| 環境変数 | 既定値 | 説明 |
| --- | --- | --- |
| `CTI_API_URL` | 空 | CTI API のエンドポイント URL |
| `CTI_API_KEY` | 空 | `X-API-KEY` に送る値。**ALPS 側の `CAPIS_API_SECRET_KEY` と一致させる** |
| `CTI_CALLBACK_TOKEN` | 空 | PBX からのコールバックを検証するトークン |
| `CTI_API_VERIFY_TLS` | `False` | PBX が自己署名証明書のため既定で検証しない（社内閉域前提） |

### CTI ドライバ

| 環境変数 | 既定値 | 説明 |
| --- | --- | --- |
| `CTI_PROVIDER` | `simulator` | `simulator` = 検証用 / `pbx` = 本番の交換機接続 |
| `CTI_RING_SECONDS` | `2` | シミュレータの呼び出し音の秒数 |
| `CTI_PBX_HOST` | 空 | PBX ホスト（`pbx` のとき必須） |
| `CTI_PBX_PORT` | `0` | PBX ポート |
| `CTI_PBX_USERNAME` | 空 | PBX 接続ユーザー |
| `CTI_PBX_SECRET` | 空 | PBX 接続シークレット |
| `CTI_RECORDING_DIR` | `/var/mountain/recordings` | 通話録音の保管場所 |

> 未設定のまま `CTI_PROVIDER=pbx` にすると、pbx ドライバは 503 を返します。

### 機微情報の暗号化

口座番号・カード番号は BYTEA に暗号化して保存し、
権限 `action.sensitive.reveal` の保持者のみが復号表示できます。

| 環境変数 | 既定値 | 説明 |
| --- | --- | --- |
| `SENSITIVE_ENC_KEY` | 空 | 任意の文字列。内部で SHA-256 から Fernet 鍵を導出する |

> ⚠️ 未設定の場合は**開発用の既定鍵**にフォールバックします。
> **本番では必ず環境変数で上書きしてください。**
> この値を変更すると既存の暗号化データは復号できなくなります。

### 入力補助（外部公開 API）

| 環境変数 | 既定値 | 説明 |
| --- | --- | --- |
| `GBIZ_API_TOKEN` | 空 | gBizINFO の API トークン（法人番号→企業情報）。<https://info.gbiz.go.jp/> で無料登録して取得 |

郵便番号→住所（zipcloud）と銀行・支店（bank.teraren.com）は**認証不要**のため設定は不要です。
`GBIZ_API_TOKEN` が空の場合、法人番号検索のみ 503 を返し、他の入力補助は通常どおり動作します。

### モックデータ自動初期化（DF 専用）

毎日決まった時刻に、その日に登録・編集・削除したデータを元に戻し、
同梱のモックデータだけの状態へ自動復元します。

| 環境変数 | 既定値 | 説明 |
| --- | --- | --- |
| `MOCK_RESET_ENABLED` | `False` | `true` で有効。**本番は必ず空（無効）にする** |
| `MOCK_RESET_AT` | `00:00` | 実行時刻（JST・`HH:MM`） |
| `MOCK_RESET_BASELINE_PATH` | 空 | 復元元ファイル。空なら同梱の `app/mock_baseline.sql` |

### 土台データの自動セットアップ

| 環境変数 | 既定値 | 説明 |
| --- | --- | --- |
| `AUTO_PROVISION_ENABLED` | `True` | 空の DB に初回接続したとき、区分マスタ・権限・ロール・着信アナウンス定義・システム利用者 2 件を `app/baseline.sql` から自動生成する（冪等） |

有効にしておくと、本番は「空のデータベースを用意して起動するだけ」で初期化が完了します。
既にデモ seed が入っている環境では「導入済み」と判定して何もしません。

### Docker Compose 用

| 環境変数 | 既定値 | 説明 |
| --- | --- | --- |
| `WEB_PORT` | `8080` | フロント（nginx）を公開するホストポート |

---

## ALPS（services/alps/）

### CTI API 設定（config.php）

`services/alps/var_www_html/cti_apis/config.example.php` をコピーして `config.php` を作成します。

```bash
cp config.example.php config.php
chmod 640 config.php && chown root:apache config.php
```

#### API 認証キー

| 定数 | 説明 |
| --- | --- |
| `CAPIS_API_SECRET_KEY` | CTI API の `X-API-KEY`。**MOUNTAIN アプリの `CTI_API_KEY` と一致させる**<br>生成例: `openssl rand -base64 48 \| tr -d '/+=' \| cut -c1-50` |
| `BREW_TAP_API_SECRET_KEY` | Brew TAP API の `X-API-KEY`。環境変数 `BREW_FREEPBX_API_KEY` があればそちらが優先 |

#### Asterisk AMI

| 定数 | 既定値 | 説明 |
| --- | --- | --- |
| `AMI_HOST` | `127.0.0.1` | AMI ホスト。**localhost 固定を推奨** |
| `AMI_PORT` | `5038` | AMI ポート |
| `AMI_USERNAME` | — | AMI 専用ユーザー名 |
| `AMI_SECRET` | — | AMI パスワード |
| `AMI_TIMEOUT` | `3` | 接続タイムアウト（秒） |

`/etc/asterisk/manager_custom.conf` の設定例:

```ini
[cti_api]
secret = <強力なランダム文字列>
deny   = 0.0.0.0/0.0.0.0
permit = 127.0.0.1/255.255.255.255
read   = system,call,user
write  = system,call,originate
```

#### 留守電・録音

| 定数 | 既定値 | 説明 |
| --- | --- | --- |
| `VOICEMAIL_CONTEXT` | `default` | Asterisk の voicemail コンテキスト |
| `VOICEMAIL_BASE_DIR` | `/var/spool/asterisk/voicemail/<context>` | 留守電の格納先 |
| `VOICEMAIL_STORAGE_MODE` | `file` | `file` = ファイルベース / `db` = FreePBX 15+ の ODBC ストレージ |
| `RECORDING_BASE_DIR` | `/var/spool/asterisk/monitor` | 通話録音の格納先 |

#### FreePBX データベース

DB の資格情報は FreePBX 自身の設定ファイルから読み込むため、直接記載しません。

| 定数 | 既定値 | 説明 |
| --- | --- | --- |
| `FREEPBX_CONF_PATH` | `/etc/freepbx.conf` | `$amp_conf['AMPDBUSER']` / `['AMPDBPASS']` の読み込み元 |
| `DB_HOST` | `127.0.0.1` | DB ホスト |
| `DB_DATABASE` | `asterisk` | データベース名 |
| `DB_CHARSET` | `utf8mb4` | 文字コード |

#### CORS

| 定数 | 既定値 | 説明 |
| --- | --- | --- |
| `CORS_ALLOWED_ORIGINS` | localhost:8080 / :3000 | 完全一致で許可するオリジン（JSON 配列） |
| `CORS_ALLOWED_ORIGIN_PATTERN` | 空 | 正規表現で許可するオリジン。社内ドメインなどを指定。不要なら空文字 |

#### Brew TAP

| 定数 | 既定値 | 説明 |
| --- | --- | --- |
| `TAP_CONTEXT` | `brew-tap-otp` | 発信先の dialplan コンテキスト |
| `TAP_PRIORITY` | `1` | dialplan の優先度 |
| `TAP_DEFAULT_CALLER_ID` | `Brew TAP` | 発信者番号表示 |
| `TAP_DEFAULT_TTL_SECONDS` | `600` | 一時アクセスパスの既定有効期間（秒） |

### AGI スクリプト設定（alps_config.py）

`services/alps/agi-bin/alps_config.example.py` をコピーして `alps_config.py` を作成します。

```bash
cp alps_config.example.py alps_config.py
chmod 640 alps_config.py && chown root:asterisk alps_config.py
```

#### 顧客情報 API

| 設定 | 環境変数での上書き | 説明 |
| --- | --- | --- |
| `API_KEY` | `VODKA_API_KEY` | 顧客情報 API の `X-API-KEY` |
| `SEARCH_API_TEMPLATE` | `VODKA_SEARCH_API_TEMPLATE` | 検索エンドポイント。`{caller}` が発信元番号に置換される |
| `API_TIMEOUT` | — | タイムアウト（秒）。既定 `5` |

#### Teams 通知ルーティング

| 設定 | 説明 |
| --- | --- |
| `TEAMS_ROUTES` | 着信番号（DID）ごとの通知先。`'<DID>': ('<Webhook URL>', '<表示用番号>', '<折り返しプレフィックス>')` |
| `DEFAULT_TEAMS_ROUTE` | `TEAMS_ROUTES` に一致しない場合の既定ルート |
| `TEAMS_TIMEOUT` | 通知のタイムアウト（秒）。既定 `5` |

> ⚠️ Power Automate の Webhook URL は末尾に署名（`sig=`）を含むため、**URL 自体が認証情報**です。
> URL を知っている人は誰でもフローを起動できます。設定ファイル以外に記載しないでください。

#### 音声ファイル

Asterisk の sounds ディレクトリからの相対パス（拡張子なし）で指定します。

| 設定 | 既定値 | 再生タイミング |
| --- | --- | --- |
| `SOUND_START_BGM` | `custom/ALPS_Started_BGM` | 応答直後 |
| `SOUND_START_ANNOUNCE` | `custom/ALPS_Start_Announce` | 照会開始の案内 |
| `SOUND_ALLOWED_BGM` | `custom/ALPS_Allowed_BGM` | 許可時 |
| `SOUND_END_ALLOWED` | `custom/ALPS_End_Allowed` | 許可時の終了案内 |
| `SOUND_DENIED_BGM` | `custom/ALPS_Denied_BGM` | 拒否時 |
| `SOUND_DENIED_INTRO` | `custom/ALPS_Denied_1` | 拒否案内の冒頭 |
| `SOUND_DENIED_OUTRO` | `custom/ALPS_Denied_99` | 拒否案内の末尾 |
| `SOUND_DENIED_ANONYMOUS` | `custom/ALPS_End_Anonymouns` | 非通知拒否時 |
| `SOUND_ERROR` | `custom/ALPS_Error_Announce` | 想定外エラー時 |

#### 拒否理由コード

`SOUND_DENY_REASONS` と `DENY_REASON_LABELS` の 2 つで、音声と Teams カードの表示文言を対応付けます。

| コード | 既定の表示文言 | 音声 |
| --- | --- | --- |
| `1` | 総合的判断による拒否 | `custom/ALPS_Denied_GeneralReason` |
| `2` | 複数回の間違い電話による拒否 | `custom/ALPS_Denied_ManyInvalidCall` |
| `3` | 一時的な拒否 | `custom/ALPS_Denied_Timeout` |

---

## Teams Bot（services/teams-bot/）

Bot の実行基盤は Dokploy 上です。公開経路、Microsoft 側の登録、Teams アプリパッケージの作成は
[Teams Bot の README](../services/teams-bot/README.md) を参照してください。
接続確認用の応答 Bot と、任意設定の本人サインイン型契約検索に対応します。
検索は既存の業務 API の認証・RBAC を使用し、個人チャットだけに結果を返します。
既存の ALPS 通知、業務 API、DB、RBAC 自体は変更しません。

`services/teams-bot/.env.example` は項目のテンプレートです。
実値は Git 管理外の `.env` または Dokploy の実行時環境変数に設定します。

| 環境変数 | 既定値 | 説明 |
| --- | --- | --- |
| `CLIENT_ID` | 空（必須） | Bot 専用 Entra アプリの Application (client) ID。Azure Bot の Microsoft App ID と一致 |
| `CLIENT_SECRET` | 空（必須） | 同アプリのクライアントシークレットの **Value**。Secret ID ではない。イメージに含めない |
| `TENANT_ID` | 空（必須） | 同アプリの Directory (tenant) ID。単一テナントで受信側のテナントも照合 |
| `PORT` | `3978` | コンテナ内部の HTTP 待ち受けポート。Dokploy の Container Port と一致させる |
| `NODE_ENV` | イメージでは `production` | 開発用 Playground エントリーポイントは `production` では起動しない |
| `MOUNTAIN_API_BASE_URL` | 空 | 任意の契約検索用 HTTPS origin。パス・query・fragment・認証情報は禁止。空なら OAuth 接続名も空にする |
| `MOUNTAIN_OAUTH_CONNECTION_NAME` | 空 | 任意の契約検索用 Azure Bot OAuth 接続名。API URL とセットで指定。シークレットは指定しない |
| `BOT_DOMAIN` | 空 | パッケージ用。スキーム・パスなしの公開 FQDN。コンテナ実行には不要 |
| `TEAMS_APP_ID` | 空 | パッケージ用。Teams アプリ自体の固定 GUID。Bot の `CLIENT_ID` とは別 |

必須の認証情報が不足している場合は、認証省略にフォールバックせず起動を拒否します。
本番エントリーポイントでは `DANGEROUSLY_ALLOW_UNAUTHENTICATED_REQUESTS` を設定しても
JWT 検証は無効になりません。
`npm run playground` は認証なしの開発専用で、127.0.0.1 のみで待ち受けます。
本番の公開経路へ接続してはいけません。
Playground は検索設定を受け取らず、実際の MOUNTAIN API や OAuth へ接続しません。

契約検索を有効にする前に、[Teams Bot の OAuth 設定](../services/teams-bot/README.md#7-mountain-契約検索任意設定)
を実施し、新しいコードで Bot を再配備します。`MOUNTAIN_API_BASE_URL` は既存環境では
`https://mountain-prod.intra.hdk-atom.jp` です。検索語は 1〜200 文字、結果は最大 5 件です。
本人の委任トークンだけを利用し、Bot のアプリトークン・共有管理者・開発用認証へフォールバックしません。
API の公開設定で Entra 認証と `TENANT_ID` の一致を確認できなければ検索を停止します。
Azure Bot の OAuth クライアントシークレットは Azure の接続設定にだけ保存し、GitHub には登録しません。
既定の OAuth 一時状態はプロセス内のため、単一インスタンスで運用します。

公開 HTTPS の Messaging endpoint は `/api/messages`、プロセスのヘルスチェックは `/healthz` です。
Cloudflare は Full (strict)、Dokploy 側も有効な証明書を使い、
Bot の API に対話ログインや JavaScript Challenge を要求しない構成にします。

### GitHub Actions（Teams アプリパッケージ）

`.github/workflows/teams-app-package.yml` は、Teams の ZIP の生成・検証と、
Actions 成果物への保存までを行います。**組織内アプリカタログへの自動公開は無効です。**
生成した ZIP は管理者が Teams 管理センターへ手動アップロードします。
Docker / GHCR / Dokploy の更新とは別です。
詳しい設定手順は [Teams Bot の README](../services/teams-bot/README.md#6-github-actions-による-teams-アプリパッケージの配備) を参照してください。

**次の 3 項目を Repository variables に登録します。Environment variables と Secrets は不要です。**
登録画面は **Settings → Secrets and variables → Actions → Variables → New repository variable** です。
ZIP 生成ジョブは Environment を指定していないため、パッケージ用の値を Environment variables にだけ
登録しても参照できません。YAML の `env:` と GitHub Settings の Environment variables は別の概念です。

| 設定 | 保存先 | 説明 |
| --- | --- | --- |
| `TEAMS_APP_ID` | Repository Variable | manifest の固定アプリ ID。更新でも変更しない |
| `BOT_CLIENT_ID` | Repository Variable | Bot 本体の Entra client ID。Dokploy の `CLIENT_ID` と同じ |
| `BOT_DOMAIN` | Repository Variable | 公開 FQDN。スキーム・パスなし |
| `version` | `workflow_dispatch` の任意入力 | 今回の ZIP の `major.minor.patch`。空なら manifest の `version` |

`GITHUB_TOKEN` の手動登録と、Bot 本体の `CLIENT_SECRET` の GitHub への登録は不要です。
公開ジョブはワークフローから外しており、Environment の承認や Entra への接続は行いません。

設定済みの `TEAMS_TENANT_ID`、`TEAMS_PUBLISHER_CLIENT_ID`、
`TEAMS_PUBLISHER_CLIENT_SECRET`、`teams-app-production` は、現在の CI の実行には不要です。
公開用 Entra アプリの API 許可やディレクトリロールも CI ビルドには使いません。
これらの既存設定の削除・失効・権限解除は、この変更では行いません。
他の利用がないことを確認したうえで、管理者が別途整理してください。
Dokploy の Bot 本体に必要な `CLIENT_ID`、`CLIENT_SECRET`、`TENANT_ID` は引き続き保持します。

現在の公開スクリプトが使用する Graph 公開 API はアプリ専用認証に対応していません。
自動公開を再開する前に認証方式を再設計し、旧公開ジョブをそのまま戻さないでください。
CI はカタログの既存バージョンや公開状態を確認しないため、手動アップロード時に管理者が確認します。

---

## 環境ごとの設定方針

コードは全環境で同一とし、**環境変数のみで差し替える**方針です（DF ≡ Prod）。

| 設定 | DF（開発・テスト・検証） | 本番 |
| --- | --- | --- |
| `AUTH_MODE` | `dev`（Entra 登録が整うまで） | `entra` |
| `CTI_PROVIDER` | `simulator` | `pbx` |
| `MOCK_RESET_ENABLED` | `true` | **空（無効）** |
| `AUTO_PROVISION_ENABLED` | `True`（seed 済みなら no-op） | `True`（空 DB から土台生成） |
| `CORS_ORIGINS` | `*` | 同一オリジンに制限 |
| `SENSITIVE_ENC_KEY` | 開発用の値 | **専用の値を必ず設定** |
| `POSTGRES_PASSWORD` | 開発用の値 | **強固な値へ変更** |

### 本番で必ず確認すること

- [ ] `SENSITIVE_ENC_KEY` を設定した（既定鍵のままにしない）
- [ ] `POSTGRES_PASSWORD` を変更した
- [ ] `AUTH_MODE=entra` にした
- [ ] `MOCK_RESET_ENABLED` が空である
- [ ] `CORS_ORIGINS` を同一オリジンに制限した
- [ ] `CTI_API_KEY` と ALPS 側 `CAPIS_API_SECRET_KEY` が一致している
- [ ] `.env` / `config.php` / `alps_config.py` のパーミッションを絞った
