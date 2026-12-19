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
  - [Entra 起点のパスワード再設定・オペレータ TAP](#entra-起点のパスワード再設定オペレータ-tap)
  - [緊急アカウント監視](#緊急アカウント監視)
  - [JIT（特権ロールの一時付与）](#jit特権ロールの一時付与)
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

### Entra 起点のパスワード再設定・オペレータ TAP

MOUNTAIN の AD 管理画面で、`directory_operator` が対象を確認して実行します。
MOUNTAIN の管理者であるだけでは実行できません。追加のセルフサービス本人認証や別の SSO
システムは導入しません。既存の MOUNTAIN 認証と、操作担当者自身の Entra 権限を使用します。

AD に仮パスワードを設定し `pwdLastSet=0` にする従来の経路では、Connect の
`userForcePasswordChangeOnLogonEnabled` が無効の場合、その仮パスワードは PHS の対象外です。
PHS は通常約 2 分周期ですが、待ち時間を固定しても同期完了の証明にはなりません。
新モードは AD 変更後にクラウドのフラグだけを付けるのではなく、Graph の
`authenticationMethod: resetPassword` に MOUNTAIN 生成パスワードを渡します。
Entra 起点の再設定、構成済み AD への書き戻し、次回サインイン時のパスワード変更要求を、
Microsoft のサポートされる経路で実行します。

#### 有効化の手順

1. Entra Connect または Cloud Sync と SSPR の**実際のパスワード書き戻し**を構成・確認し、
   パスワード書き戻しを使う対象ユーザーそれぞれに対応ライセンス（Entra ID P1/P2 または Microsoft 365 Business Premium など）
   があることを確認します。未使用の旧 `PasswordWritebackEnabled` フラグでは判定しません。
2. `ENTRA_API_CLIENT_ID` の API アプリに Microsoft Graph の**委任**
   `UserAuthenticationMethod.ReadWrite.All` と対象・グループ参照に必要な
   `User.Read.All`、`GroupMember.Read.All` を設定し、管理者の同意を取得します。
   API は検証済み MOUNTAIN アクセストークンを OBO 交換します。
   アプリケーション権限の `client_credentials` によるパスワード再設定への代替はありません。
3. 操作担当者に MOUNTAIN の `directory_operator` と、Entra の適切な管理ロールを付与します。
   通常ユーザーを対象とする場合は Authentication Administrator を使用します。
   特権アカウントに対する権限制約は Entra 側でも適用されます。
4. 復旧対象の通常ユーザーだけを含む Entra グループを作成し、
   `DIRECTORY_CLOUD_TARGET_GROUP_ID` にその object ID を設定します。
   保護対象のユーザー object ID を `DIRECTORY_CLOUD_PROTECTED_USER_IDS` にカンマ区切りで指定します。
   自分自身、同期されていないアカウント、無効なアカウント、グループ外は実行できません。
   AD と Entra は SID で照合するため、UPN が異なっていても別人に推測一致させません。
5. Entra の認証方法ポリシーで対象に TAP を許可します。
   `DIRECTORY_CLOUD_TAP_MINUTES` は 10～60 分で、既定値は 60 分です。
   ポリシーもその有効期間を許容する必要があります。TAP は一回使用型です。
6. `DIRECTORY_CLOUD_RECOVERY_ENABLED=True` に設定します。
   手順 1 を実際に確認した場合だけ `DIRECTORY_CLOUD_WRITEBACK_CONFIRMED=True` にします。
   このフラグは管理者の確認宣言であり、設定の自動検出や実環境の疎通試験ではありません。
   書き戻し未確認ではパスワード再設定を拒否しますが、TAP は発行できます。
7. Compose の API を更新し、AD 管理画面の対象ユーザーから操作を確認します。
   未設定のままでは新機能は無効で、従来の AD 機能を維持します。
   新モード有効時は AD のみの再設定を非表示にし、その API も拒否します。

#### 非同期処理と生成値の扱い

パスワード再設定の HTTP 202 は受付であり完了ではありません。画面は操作 ID を保持して
Graph の対象アカウントに結び付いた処理状態を確認し、`succeeded` の場合だけ生成値を表示できます。
待機中・結果不明・期限切れを成功と扱わず、変更や TAP 発行を自動再送しません。
タイムアウト時は画面に表示した元の操作 ID で確認し、再発行前に Entra の状態を確認してください。
画面を閉じた場合も、同じ対象を選んで「既存の操作 ID」から変更を再送せず結果を確認できます。
同じ操作 ID の送信は重複実行しません。表示期限後も外部の処理を取り消したことにはなりません。
結果不明・期限切れのパスワード再設定も、別の再設定を重ねて実行することは拒否します。
Graph の処理 URL が保存できている場合は、期限後も元の操作 ID で成否を確認できますが、
期限切れの生成値は復活しません。処理 URL も確認できなかった場合は、Entra 側で管理者が
変更の成否を確認する必要があり、MOUNTAIN は未実行や成功と推測してロックを解除しません。

TAP は AD のパスワードを変更するものではなく、Entra の一時的な認証方法です。
再発行は既存 TAP を置き換えるため、担当者の明示確認が必要です。
生成値は既存の `DIRECTORY_SECRET_KEY` で暗号化し、発行した担当者だけが期限内に一度表示できます。
既定の表示期限は `DIRECTORY_PASSWORD_REVEAL_TTL_SECONDS=900` で、TAP の有効期限も超えません。
表示 API の通信結果が不明な場合も自動再表示はしません。ブラウザーの永続ストレージや監査ログに
平文の生成値を保存しません。アカウントの切替・表示期限で画面上の生成値を消去します。
期限切れの暗号化生成値は既存 Directory の定期クリーンアップでも削除します。

参考:
[Graph パスワード再設定](https://learn.microsoft.com/en-us/graph/api/authenticationmethod-resetpassword?view=graph-rest-1.0)、
[非同期状態確認](https://learn.microsoft.com/en-us/graph/api/longrunningoperation-get?view=graph-rest-1.0)、
[TAP 発行](https://learn.microsoft.com/en-us/graph/api/authentication-post-temporaryaccesspassmethods?view=graph-rest-1.0)、
[パスワード書き戻し](https://learn.microsoft.com/en-us/entra/identity/authentication/concept-sspr-writeback)。

### Brew（サインイン復旧サポート）

Vodka の Brew の申請・承認フローを MOUNTAIN に移した機能です。
通常のパスワードを直接再設定するのではなく、Entra の **Temporary Access Pass（TAP）** を
単回使用で発行し、サインインと認証方法の再登録を支援します。

**アクセスは MOUNTAIN の RBAC から独立しています。**

| 画面 | アクセス条件 |
|---|---|
| `/brew` | ログイン不要。申請時に UPN・姓・名を照合し、Brew 利用対象グループと有効な Entra アカウントであることを確認 |
| `/brew/approvals` | Entra ID のサインインと Brew 承認グループ所属のみ。MOUNTAIN の利用権限・管理者権限・利用者レコードは不要 |
| `/brew/enrollment` | 事前登録の準備ポータル。明示的な有効化、Entra サインイン、有効なアカウントと `BREW_IDENTITY_GROUP_ID` 所属が必要。MOUNTAIN の業務権限・利用者レコードは不要 |

姓・名は、前後の空白（全角を含む）を除いて Entra の「姓」「名」と完全一致で照合します。
AD で名に空白だけを入れているアカウントは、Entra では名が空欄（null）として同期されます。
このように片方が登録されていないアカウントは、その欄を空欄のまま申請します。
姓・名の両方が空欄の申請と、両方が登録されていないアカウントは受け付けません。

申請者は登録済みのメールアドレスまたは電話番号の**どちらか一方**に届く確認コードを入力します。
新しい宛先の自由入力はできません。承認後の TAP は本人確認したブラウザの Cookie に紐づけて
表示し、申請番号だけでは取得できません。申請・承認・暗号化した TAP は PostgreSQL に保存し、
SharePoint は使用しません。

**連絡先の取得元**

| 確認先 | Microsoft Graph の取得属性 | 注意点 |
|---|---|---|
| メール | `mail`、`otherMails` | 前後の空白と大文字小文字を無視して UPN と一致する値は、表示・確認コード送信の対象から除外 |
| 電話 | `mobilePhone`、`businessPhones` | PBX 連携が設定されている場合だけ表示。AD の `mobile`・`telephoneNumber` は対応する Entra 属性へ同期された後に利用可能 |

AD の「その他」に登録する `otherTelephone`・`otherMobile`、自宅電話などは直接取得していません。
AD から Microsoft 365 へ同期される属性であっても、Graph の上記 2 属性に現れるとは限りません。
`businessPhones` は配列型ですが、Graph の仕様上、設定可能な番号は 1 件です。
追加番号も復旧先として扱うには、対象属性を確定し、管理者だけが変更できる同期属性や
読み取り専用 AD 連携の取得元を別途設計する必要があります。認証方法に登録された電話番号も別管理です。
参考：[Graph user の属性](https://learn.microsoft.com/graph/api/resources/user?view=graph-rest-1.0)、
[Entra Connect の同期属性](https://learn.microsoft.com/entra/identity/hybrid/connect/reference-connect-sync-attributes-synchronized)。

修正前に開始した未認証の申請にも UPN メールの除外を適用します。その宛先向けの確認コードは無効化し、
別の宛先を選び直しますが、送信回数・誤入力回数・再送待機時間はリセットしません。
既に本人確認・承認を終えた履歴は変更しません。代替の連絡先がない利用者は管理窓口で登録を行ってください。

| 環境変数 | 既定値 | 説明 |
|---|---|---|
| `BREW_ENABLED` | `False` | 明示的に有効化するまで API は利用不可 |
| `BREW_ENROLLMENT_ENABLED` | `False` | `/brew/enrollment` の準備案内と参照 API のみ有効化。`BREW_ENABLED=True`・有効な Brew 設定・`AUTH_MODE=entra` が前提。KYC・Face Check・自動 TAP 発行を有効化する設定ではない |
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
   Brew 承認担当者と事前登録ポータルの対象者も、SPA/API の Enterprise Application に
   サインインできるよう割り当ててください。
   MOUNTAIN の利用者グループには追加する必要はありません。
   通常はサーバー専用の Graph アプリを使います。既存の SPA/API 共通アプリを共用する場合は、
   `BREW_ALLOW_SHARED_AUTH_APP=True` とし、`BREW_GRAPH_CLIENT_ID` に同じ ID を設定します。
   共用アプリには TAP 発行などのアプリケーション権限が追加されるため、影響範囲を承認したうえで使用してください。
   共用しても `BREW_GRAPH_CLIENT_SECRET` はサーバー内だけで管理し、公開設定・フロントエンドに渡してはいけません。
   承認 API の委任スコープ・専用グループ・自己承認禁止は共用時も維持されます。
2. 利用対象者と承認担当者をそれぞれの Brew グループに登録します。
   承認・事前登録ポータル用 API のトークンには委任スコープ `access_as_user` が必要です。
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

**事前登録ポータル（準備段階）**

MOUNTAIN 内の `/brew/enrollment` は、将来の事前 KYC・Verified ID 発行に向けた
**案内・参照専用**のポータルです。公開する場合は `BREW_ENROLLMENT_ENABLED=True` にして
API を再起動します。既定は非表示・利用不可で、フロントの公開設定には表示可否だけを返します。
このフラグを有効にしても、本人確認事業者の利用契約や Face Check の課金設定は変更されません。

サインイン後、`GET /api/brew/enrollment` が署名・発行者・対象 API・有効期限を検証した
同一テナントのユーザートークンから `oid` を取得し、Graph で復旧対象グループへの所属と
アカウントの有効性を毎回確認します。入力した UPN、復旧セッションの Cookie、
管理者ロール、トークンのグループ表示だけでは代用できません。
表示する Entra ID・UPN・名前は、この本人の Graph プロファイルに限定します。
承認グループへの所属は必要なく、ポータルの利用によって承認権限や業務権限が付与されることもありません。
`AUTH_MODE=dev` による認証省略は認めません。

この段階の API は常に `stage=preparation`、`credential_status=unknown` を返し、`provider` には
`BREW_VID_ACCEPTED_ISSUER` から決まる本人確認事業者の名前（下記）を返します。
実際の証明書の保有・登録状態は照会していないため、「未登録」「発行済み」とは判定しません。
証明書仕様、Brew 連携の契約条件、料金の 3 項目は未確認と表示します。
これは外部サービスの診断結果ではなく、この版で未確定・未実装の要件の案内です。
Security Store の購入・サブスクリプション有効化と、MOUNTAIN からの独自連携は別です。
「未確認」はサブスクリプションが未有効化という意味ではなく、この API は契約状態を照会しません。
Graph／認証の通信障害や対象外アカウントはエラーとして表示し、正常な準備状況に置き換えません。
API とフロントエンドは一緒に更新してください。事業者名がない応答や有効な操作を含む応答を受け取った場合は、
フロントエンドが形式エラーとして扱い、アカウント情報や操作ボタンを表示しません。

KYC 開始・Face Check・自動 TAP 発行の capability はすべて `false` です。
これらを開始する書き込み API や結果を受け取るコールバックは実装していません。
本人確認事業者・Verified ID・Face Check の呼び出し、KYC に伴う送信や課金、本人確認書類・写真・
証明書のアップロード／保存、アカウントとの紐づけ登録も行いません。
ポータルの通信は既存の Entra サインインと Graph の本人・グループ照会のみで、
本人情報の応答には `Cache-Control: no-store` など Brew 共通の保護を適用します。
ポータルの参照は既存の復旧申請・OTP・承認状態を変更しません。

**本人確認（IDV）事業者の統一**

Microsoft Security Store では複数の事業者を購入できますが、Brew の本人確認は **1 社に統一**します。
利用者ごとに事業者をランダムに振り分ける構成は採りません。

- Entra ID のアカウント回復は、本人確認プロファイルごとに事業者を 1 つ割り当て、
  対象グループと優先順位で使うプロファイルを決めます。ランダムに振り分ける設定はありません。
- 事業者ごとに Verified ID の発行元（DID）と項目が異なります。振り分けると、失敗時の調査・問い合わせ先・
  個人情報の預け先が 2 つになり、本人確認に失敗した人が通りやすい事業者を選び直せる余地も生じます。

使う事業者は、Brew では `BREW_VID_ACCEPTED_ISSUER`（Verified ID の発行元 DID）で指定します。
画面に表示する事業者名と Face Check に使う写真の項目は、この値から次のとおり決まります。
事業者を変えるときは、この値の変更と API コンテナの再作成だけで済みます。

| 事業者 | `BREW_VID_ACCEPTED_ISSUER` | 写真の項目 |
|---|---|---|
| 1Kosmos | `did:web:identity.1kosmos.net` | `photo` |
| AU10TIX | `did:web:www.au10tix-vid.com` | `photo` |
| IDEMIA | `did:web:entra-global-payasyougo.us.did.idemia.io` | `portrait` |

どの事業者も、Verified ID の種類は `VerifiedIdentity` です（`BREW_VID_CREDENTIAL_TYPE`）。
表にない発行元は「Verified ID」と表示し、写真の項目は `photo` とします。
Entra のアカウント回復のプロファイルでも、同じ事業者を選んでください。

本番では AU10TIX を使っています（2026 年 9 月時点）。評価では、日本の運転免許証の読み取りが何度か失敗した後に成功しました。
読み取りに失敗する場合は、照明の反射を避けて撮影し直すよう案内してください。事業者の評価では次の点にも注意してください。

- 海外の事業者は、日本国内の身分証の読み取りに対応していない場合があります。
  パスポートは読み取れる可能性が高いものの、氏名がローマ字になるため、Entra の名・姓（漢字）と一致しません。
- **マイナンバーカードの裏面（個人番号）は撮影しないでください。** 番号法により、法律で定められた目的以外で
  個人番号を収集・保管することはできません。
- 身分証の画像は海外で処理されます。個人情報保護法の越境移転の扱いとして、利用者への説明と同意を用意してください。

Security Store で購入したプランは、アカウント回復などの Entra の標準機能で使うためのものです。
プランは購入後、Azure ポータルのリソースで「今すぐアカウントを構成する」を選び、事業者のページで有効化します。
MOUNTAIN の独自画面から KYC を開始するには、事業者との直接契約と API 連携が別途必要です。
秘密情報はフロントエンド・ログ・リポジトリに含めません。

**Verified ID・アカウント回復の構成（A 経路）**

A 経路の「KYC → Verified ID → Face Check → TAP」は、MOUNTAIN ではなく
**Microsoft Entra ID のアカウント回復（Account recovery）**で構成します。前提は次のとおりです。

- 対象ユーザーごとの Entra ID P1 ライセンス
- Verified ID の設定（組織の DID とドメインの確認）が完了していること
- Face Check。Entra Suite がない場合は、Verified ID の概要画面の「アドオン」で Face Check を有効にし、
  課金用の Azure サブスクリプションを関連付けます。アドオンは Verified ID のオーソリティ単位です。
  Verified ID を設定し直した場合は、新しいオーソリティで改めて有効にします。
- 構成する管理者に、認証管理者以上のロールと、課金用サブスクリプションの共同作成者ロール

手順：

1. **認証方法のポリシー**：一時アクセス パス（TAP）とパスキー（FIDO2）の対象に、回復の対象グループを含めます。
   回復では必ず TAP が発行され、その後にパスキーの登録を求めます。
2. **氏名の照合**：身分証の名・姓と、Entra の「名」「姓」だけを照合します。表示名や UPN は使いません。
   名・姓が空欄のユーザーは回復できません。AD から同期しているユーザーは AD 側で修正します。
   日本の運転免許証などは漢字、パスポートはローマ字で氏名が記載されます。
   Entra の表記と同じ文字種の書類を使うよう案内してください。
   従業員名（通称）と本名が異なる場合、拡張属性に本名を入れても照合には使われません。
   カスタム認証拡張も、既定の「名」「姓」の照合に追加して行うものです。
   このような利用者は、アカウント回復の対象から除外し、下記の C 経路（または B 経路）で復旧します。
3. **プロファイルの作成**：Entra 管理センターの「Entra ID」→「アカウントの回復」→「プロファイル」→「追加」で作成します。
   - 回復モード：**評価（Evaluation）**
   - 対象：少人数の検証用グループ。TAP とパスキーの対象にも含めます。緊急用アカウントと高権限の管理者は除外します。
   - 事業者：`BREW_VID_ACCEPTED_ISSUER` と同じ事業者（現在は **AU10TIX**）
   - 照合の信頼度：**Relaxed**。同姓同名の利用者がいる場合は、カスタム認証拡張で社員番号などを追加で照合します。
4. **評価モードでの確認**：検証用ユーザーが、サインイン画面の「その他のサインイン方法」→「アカウントを回復する」から、
   事業者での本人確認、Authenticator への Verified ID の保存、Face Check まで進められることを確認します。
   評価モードでは TAP は発行されません。回復の選択肢は、過去にサインインしたことがあるアカウントにだけ表示されます。
5. **本番モードへの切り替え**：プロファイルを編集して回復モードを本番（Production）にし、
   対象を Brew の復旧対象グループに広げます。
   本番モードでは、本人確認と Face Check だけで対象アカウントに TAP が発行されます。
   全体管理者などの高権限アカウントは「除外」タブのグループ（例 `SG_BREW_RECOVERY_EXCLUDED`）に入れて対象から外し、
   緊急用アカウントなど人の確認を挟む手段で復旧します（Microsoft の推奨）。除外はすべてのプロファイルに適用されます。
   除外したアカウントも、取得済みの Verified ID は C 経路で引き続き使えます。
6. **条件付きアクセス**：回復中にも適用されます。レポート専用のポリシーは、サインインログで影響を確認してから有効にします。

参照: [アカウント回復の概要](https://learn.microsoft.com/entra/identity/authentication/concept-account-recovery-overview)、
[アカウント回復の構成](https://learn.microsoft.com/entra/identity/authentication/how-to-account-recovery-enable)、
[Face Check](https://learn.microsoft.com/entra/verified-id/using-facecheck)、
[IDV パートナー](https://learn.microsoft.com/entra/verified-id/idv-partners)。

**C 経路：本人確認用アカウントと Verified ID（従業員名が本名と異なる利用者）**

業務アカウント（従業員名）とは別に、名・姓が本名の「本人確認用アカウント」を用意し、
業務アカウントのカスタム セキュリティ属性で紐づけます。流れは次のとおりです。

1. 利用者が `/brew` で業務アカウントの UPN と姓・名を入力します（B 経路と同じ照合）。
2. 業務アカウントが `BREW_LINKED_GROUP_ID` の SG に所属し、属性に本人確認用アカウントが記録されていれば、
   「本人確認用アカウントでサインイン」を表示します。紐づけ先は画面に表示しません。
3. 利用者が本人確認用アカウントでサインインします（ポップアップ、毎回の資格情報入力）。
   サーバーは、トークンが紐づけ先の本人のものか、サインインから 10 分以内か、
   本人確認用アカウントが有効で `BREW_LINKED_IDENTITY_GROUP_ID` に所属し名・姓があるかを確認します。
   取得したトークンは 1 回の要求だけに使い、ブラウザーのサインイン状態は残しません。
4. Brew が Verified ID の提示要求（`BREW_VID_ACCEPTED_ISSUER` の `BREW_VID_CREDENTIAL_TYPE`、Face Check 付き）を作成し、
   QR コードとスマートフォン用のリンクを表示します。1 申請あたり 3 回まで、1 回の QR は 5 分で失効します。
5. Microsoft からの結果を `/api/brew/vid/callback` で受け取ります。
   発行元・種類・失効状態・有効期限・Face Check のスコア（`BREW_VID_FACE_CHECK_THRESHOLD` 以上）と、
   証明書の氏名が本人確認用アカウントの名・姓と一致することを確認します。
   氏名は全角・半角、姓名の順序、空白の違いを吸収して照合します。
6. 確認できたら、担当者の承認なしで**業務アカウント**の TAP を発行し、登録済みメールアドレスへ通知します。
   発行の直前にも、紐づけと両アカウントの状態を確認し直します。承認画面の履歴には自動発行として表示します。

本人確認用アカウントにサインインできない場合や、端末を替えて Verified ID がない場合は、
先にそのアカウントを Entra のアカウント回復（A 経路の手順）で回復します。
このとき事業者の Verified ID が Authenticator に保存され、手順 4 で提示できます。
業務アカウントに登録済みの連絡先があれば、B 経路も引き続き選べます。

設定値（すべて有効な値のときだけ C 経路を表示します。誤りがあっても B 経路は動作し、起動ログに項目名を出します）：

| 設定 | 内容 |
|---|---|
| `BREW_LINKED_ENABLED` | `True` で有効 |
| `BREW_LINKED_GROUP_ID` | C 経路を使う業務アカウントの SG。業務アカウントは `BREW_IDENTITY_GROUP_ID` にも所属させる |
| `BREW_LINKED_IDENTITY_GROUP_ID` | 本人確認用アカウントの SG。Brew の既存グループや MOUNTAIN のグループとは別にする |
| `BREW_LINKED_ATTRIBUTE_SET` / `BREW_LINKED_ATTRIBUTE_NAME` | 業務アカウントのカスタム セキュリティ属性（既定 `BrewRecovery` / `LinkedIdentityObjectId`）。値は本人確認用アカウントの**オブジェクト ID** |
| `BREW_VID_AUTHORITY` | 検証者として使う組織の Verified ID の DID（例：`did:web:...`） |
| `BREW_VID_CALLBACK_URL` | 結果を受け取る外部 URL。パスは `/api/brew/vid/callback` 固定 |
| `BREW_VID_CALLBACK_KEY` | 結果通知に付ける秘密の値（32～128 文字の URL-safe な乱数）。サーバーで生成し、表示・記録しない |
| `BREW_VID_ACCEPTED_ISSUER` / `BREW_VID_CREDENTIAL_TYPE` | 信頼する発行元の DID と種類。既定は AU10TIX の `did:web:www.au10tix-vid.com` / `VerifiedIdentity`（本番も AU10TIX）。画面の事業者名と写真の項目もこの値で決まる |
| `BREW_VID_FACE_CHECK_THRESHOLD` | Face Check の一致度のしきい値（50～100、既定 70） |

Entra とネットワークの準備：

1. **SG**：業務アカウント用（例 `SG_BREW_LINKED`）と本人確認用アカウント用（例 `SG_BREW_IDENTITY_ACCOUNTS`）を作成します。
   業務アカウント用の SG は、アカウント回復のプロファイルから除外します。
2. **本人確認用アカウント**：名・姓を、使う身分証と同じ表記（漢字またはローマ字）の本名にします。
   Entra ID P1 ライセンスを割り当て、作成後に一度サインインしておきます。
   TAP とパスキーの対象、アカウント回復のプロファイルの対象、MOUNTAIN のアプリの割り当てに含めます。
   表示名は照合に使わないため、本名以外にできます。
3. **カスタム セキュリティ属性**：属性セット `BrewRecovery` に文字列の属性 `LinkedIdentityObjectId` を定義し、
   業務アカウントに本人確認用アカウントのオブジェクト ID を設定します。
   定義と割り当てには「属性の定義管理者」「属性の割り当て管理者」のロールが必要です（全体管理者にも既定では権限がありません）。
   AD から同期しているアカウントにも Entra 側で設定できます。
4. **アプリの権限**：`BREW_GRAPH_CLIENT_ID` のアプリに、Microsoft Graph の `CustomSecAttributeAssignment.Read.All` と、
   Verifiable Credentials Service Request の `VerifiableCredential.Create.PresentRequest`（いずれもアプリケーション権限）を追加し、
   管理者の同意を与えます。
5. **Face Check**：Verified ID のオーソリティで Face Check アドオンを有効にします（A 経路と共通）。
6. **受信口**：Microsoft が結果を送れるよう、アプリケーション プロキシで受信口だけを公開します。
   - 受信口専用のホスト名（例 `brew-callback.<社内ドメイン>`）の A レコードを、コネクターが参照する DNS に追加します。
   - リバースプロキシでは、そのホスト名で `POST /api/brew/vid/callback` だけを API へ転送し、それ以外は拒否します。
     結果通知には証明書の写真が含まれるため（実測で約 260 KB）、受け付けるサイズの上限を 2 MB にします。
     公開の Brew API（`/api/brew/`）の上限 16 KB は、この受信口には適用しません（`app/frontend/nginx.conf`）。
   - アプリケーション プロキシの内部 URL は `https://<受信口のホスト名>/api/brew/vid/`、事前認証は**パススルー**にします。
     Microsoft のサービスは Entra にサインインできないため、事前認証は使えません。代わりに `BREW_VID_CALLBACK_KEY` で認証します。
   - `BREW_VID_CALLBACK_URL` には、公開した外部 URL に `callback` を付けた値を設定します。
7. **条件付きアクセス**：本人確認用アカウントの SG に、MOUNTAIN のアプリへのサインイン時のパスキーと、
   サインインの頻度「毎回」を要求します。

費用は、Face Check が 1 回ごと、事業者の本人確認が回復のたびにかかります。
Verified ID の提示そのものが事業者側の課金対象になるかは、契約条件を確認してください。

**今後の初回登録（未実装）**

初回登録は、作成済み Entra アカウントに対する管理者発行の招待を入口にする計画です。
「本人確認事業者で KYC → Verified ID を Authenticator に保存 → 提示と Face Check →
MOUNTAIN 内のビデオ本人確認 → 管理者承認 → 一回限りの TAP → 初回サインイン・認証方法登録」とします。
ビデオ本人確認は、管理者と申請者が参加し、申請者の映像が有効な状態で **連続60秒以上**が必要です。
待機時間は含めず、切断・退室・映像停止で0秒に戻します。60秒経過だけでは自動承認せず、
本人確認を行った管理者が承認します。サーバー側の通話証跡を承認条件とし、
ブラウザのタイマーや「実施済み」の申告だけでは代用しない設計です。
これらの招待・通話・承認処理はこの版にはなく、現在のポータルの Entra サインイン要件も緩和しません。

Entra のアカウント回復は、サインインしたことがあるアカウントが対象のため、初回登録には使えません。
MOUNTAIN から事業者の本人確認を開始する方法・利用権・料金と、証明書の有効期限・失効・
アカウントとの紐づけの仕様は、事業者との直接契約の要否を含めて別途確認します。
A 経路は上記の Entra のアカウント回復で提供し、MOUNTAIN からプロファイルや TAP を操作する機能はありません。
C 経路は MOUNTAIN が Verified ID の検証者として提示を求めるだけで、事業者の本人確認は開始しません。
既存 B 経路の「電話 **または** メールの OTP → 人手承認 → TAP」と UPN メール除外は維持します。

**電話の確認コード送信が 502 になる場合**

`/api/brew/send-code` は PBX の通信・HTTP 応答・JSON 応答の検証に失敗すると 502 を返します。
502 だけでは AMI や外線発信の障害とは断定できません。API のログの
`Brew OTP delivery failed` と `operation=pbx_otp` を確認し、次の順に切り分けます。

1. **MOUNTAIN API の実行環境から** `BREW_FREEPBX_API_URL` の DNS・接続・TLS を確認します。
   証明書の期限・ホスト名・中間証明書を確認し、更新後はその URL の TLS 終端へ新しい証明書を適用して
   必要なサービスを再読み込みします。証明書ファイルの更新だけでは、古い証明書が配信され続ける場合があります。
   `BREW_FREEPBX_VERIFY_TLS=False` にして回避しないでください。
2. 認証キーなしで PBX API を開いたときの **401 は正常な認証拒否**です。
   TLS と HTTP の到達確認には使えますが、API キーの一致・AMI 接続・実際の電話着信の確認にはなりません。
3. PBX 側で API キー、AMI の接続・認証・Originate 権限、dialplan、外線プレフィックス、
   登録番号の形式が外線ルートに一致することを確認します。API キー・OTP・宛先・応答本文を診断ログに出力しないでください。
4. 復旧後は本人の操作で確認コードを送信し、着信とコード入力を確認します。失敗した送信も回数に含まれるため、
   60 秒の再送待機と回数制限を守り、診断スクリプトから自動で発信を繰り返さないでください。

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

### 緊急アカウント監視

**既定は無効です。コードの配置や証明書の登録だけでは継続監視は開始されません。**
本番専用の `emergency-monitor` ワーカーが300秒間隔で収集し、PostgreSQL にイベント・通知履歴を1年間保存します。
Web API、Brew の申請処理、DF の初期化スケジューラとは独立して動作します。
アカウント停止、認証方法変更、TAP 発行、条件付きアクセス変更は行いません。

#### 収集範囲と通知の意味

- Microsoft Graph v1.0 の `auditLogs/signIns` が提供する対象ユーザーの対話型サインイン
  （成功・失敗）と、`auditLogs/directoryAudits` の関連イベントを収集します。
  ディレクトリ監査は対象ユーザーによる操作、対象リソース、変更属性の構造化された旧値・新値の
  対象ID/UPNへの明示的な参照を確認します。対象IDフィルターだけでは漏れる参照を拾うため、
  時間範囲を指定してテナントの監査を取得し、無関係なイベントはメモリ上で除外します。
- **非対話型サインインの網羅は保証しません。** 対象ユーザーへの参照がないテナント全体の
  ポリシー変更もこの監視だけでは検出できません。
  `AuditLog.Read.All` はテナント全体への読み取り権限であり、ユーザーフィルターは認可境界ではありません。
- 最初は過去24時間を収集し、その後も遅着ログのために重複範囲を取得します。
  初回から通知を有効にすると、既存の過去イベントも通知対象になります。起動前に宛先と対象期間を確認してください。
  有限の再取得範囲より遅れて到着したログや、Entra側の保持期限を過ぎたログの復元は保証しません。
  5分間隔は実行間隔であり、Entra側の遅延を含む「5分以内の通知保証」ではありません。
- イベントIDで重複排除し、イベント保存と送信待ち登録を同じトランザクションで行います。
  ページ途中の失敗や再起動ではチェックポイントから再開し、全ページ完了前に収集成功とは判定しません。
  生の監査応答、アクセストークン、署名アサーション、秘密鍵はDBやログに保存しません。
- メール宛先と **Teamsチャネルのメールアドレス** に別々の送信要求を作成します。
  一方の失敗で他方の結果を失わない構成ですが、両方とも Exchange の配送基盤に依存します。
  Teams URL、Webhook URL、配布リスト経由のチャネル指定は使用しません。
- Graph `sendMail` の HTTP 202 を **送信受付** と記録します。メール受信・Teamsへの表示完了ではありません。
  通信切断や受付後のDB更新前の停止では結果が不明となり、再試行で重複する可能性があります。
  ローカルの重複排除は外部サービスとの exactly-once 配送を保証しません。
  メール不達通知、Teams側の送信者制限、チャネルへの実表示は別途確認してください。

#### 分離する資格情報

| 用途 | 設定・権限 |
| --- | --- |
| 監査取得アプリ | 専用 Entra アプリ、証明書認証、アプリケーション権限 `AuditLog.Read.All` のみ |
| 通知アプリ | 別の Entra アプリ・別鍵。Exchange Online Application RBAC の `Application Mail.Send` を送信元メールボックス1件に限定 |
| DB ワーカー | APIと同じDB内の監視専用テーブルだけに DML 権限を持つログイン。業務/Brewテーブルやスキーマ作成権限は不要 |
| API / ブラウザー | APIの既存DB接続で管理者向け状態を参照。監視・通知の秘密鍵をマウントせず、ブラウザーへ資格情報を返さない |

監査取得用にメール送信権限を追加しません。緊急アカウント自体や Brew の TAP/リセット資格情報も使用しません。
通知アプリにはスコープなしの Entra `Mail.Send` を付与しないでください。
Entra側の許可と Exchange Application RBAC は**加算**されるため、広い許可を残してスコープを追加しても制限になりません。
Exchange のスコープは「送信元」を限定します。「送信先」の限定はアプリ構成によるもので、同じ認可制限ではありません。

通知用アプリの構成は承認を得た管理者が次の順で行います。既存アプリの権限は変更しません。

1. 既存の送信元を `Get-EXOMailbox` で確認し、メールボックスの種別、主SMTPアドレス、
   `ExternalDirectoryObjectId` を確定します。連絡先や配布グループを送信元として扱いません。
2. シングルテナントの通知専用アプリとサービスプリンシパルを作成します。
   新しい秘密鍵は本番ホストで生成し、組織のCAで発行した公開証明書だけをアプリへ登録します。
   秘密鍵を作業端末、ソース管理、ブラウザーへ持ち出しません。監査取得用の既存鍵も流用しません。
3. Exchangeの `New-ServicePrincipal` にクライアントIDと **Enterprise ApplicationのオブジェクトID**
   を登録します。App RegistrationのオブジェクトIDとの取り違えを避けてください。
4. `ExternalDirectoryObjectId` の完全一致等で対象メールボックス1件だけの Management Scope を作成し、
   `New-ManagementRoleAssignment` で `Application Mail.Send` をそのスコープ付きで割り当てます。
   フィルターのプレビュー結果がちょうど1件であることを確認してください。
5. `Test-ServicePrincipalAuthorization` で送信元の許可と別メールボックスの拒否を確認します。
   このコマンドは Entra 側の追加許可を評価しないため、広い Entra 許可がないことも別途確認します。
   反映には最大2時間程度のキャッシュ影響があり、テストコマンドの成功だけで実APIの反映を断定しません。
6. Teamsでチャネルメール機能の有効化と送信者制限を確認し、承認された試験メールで
   通常の受信先とチャネルの実表示をそれぞれ確認します。202だけで試験完了にしません。

#### 設定値

| 環境変数 | 既定値 | 内容 |
| --- | --- | --- |
| `EMERGENCY_MONITOR_ENABLED` | `False` | APIの監視スキーマ準備とワーカー収集の明示的な有効化 |
| `EMERGENCY_MONITOR_ENVIRONMENT` | `disabled` | 稼働時は明示的に `production`。DFで有効にしない |
| `EMERGENCY_MONITOR_DATABASE_URL` | 空 | 監視テーブルだけにアクセスできる PostgreSQL ワーカー接続 |
| `EMERGENCY_MONITOR_TENANT_ID` | 空 | 監視するテナントID |
| `EMERGENCY_MONITOR_TARGET_USER_ID` | 空 | 対象ユーザーの不変な Entra オブジェクトID |
| `EMERGENCY_MONITOR_TARGET_UPN` | 空 | 表示と監査内の明示的なUPN参照の照合用。対象IDの代用ではない |
| `EMERGENCY_MONITOR_READER_CLIENT_ID` | 空 | 監査取得専用アプリのクライアントID |
| `EMERGENCY_MONITOR_READER_CERTIFICATE_PATH` / `EMERGENCY_MONITOR_READER_PRIVATE_KEY_PATH` | Composeで設定 | コンテナー内の取得用証明書・秘密鍵 |
| `EMERGENCY_MONITOR_NOTIFICATIONS_ENABLED` | `False` | 実メール送信を明示的に有効化 |
| `EMERGENCY_MONITOR_SENDER_CLIENT_ID` | 空 | 監査取得アプリとは別の送信専用クライアントID |
| `EMERGENCY_MONITOR_SENDER_CERTIFICATE_PATH` / `EMERGENCY_MONITOR_SENDER_PRIVATE_KEY_PATH` | Composeで設定 | コンテナー内の送信用証明書・秘密鍵 |
| `EMERGENCY_MONITOR_MAIL_FROM` | 空 | RBACで許可された送信元1件 |
| `EMERGENCY_MONITOR_EMAIL_TO` | 空 | 通常の通知先1件 |
| `EMERGENCY_MONITOR_TEAMS_EMAIL_TO` | 空 | Teamsの［メールアドレスを取得］で得た宛先1件 |
| `EMERGENCY_MONITOR_HOST_CREDENTIALS_DIR` | `/etc/mountain-emergency-monitor/credentials` | ホスト上の監視専用資格情報ディレクトリ。既存ディレクトリのみ読み取り専用マウント |
| `EMERGENCY_MONITOR_UID` / `EMERGENCY_MONITOR_GID` | `65532` | 実行UID/GID。この用途に予約し、他用途と共用しない |

ワーカーは `EMERGENCY_MONITOR_` 環境変数だけを読み、APIの `.env` 全体や `BREW_*` の秘密を継承しません。
API自身は `AUTH_MODE=entra`、`MOCK_RESET_ENABLED=False` が必要です。
同じ監視DBを別テナント・別対象のチェックポイントとして再利用しないでください。

#### 展開と停止

既存本番の変更と競合しないように、事前の構成確認・バックアップ・承認を行い、差分だけを適用します。
ソースツリーや `.env`、Compose全体の上書きはしません。

APIの `EMERGENCY_MONITOR_ENABLED=True` による起動時に、既存ボリュームでも
監視用スキーマを冪等に準備します。`AUTO_PROVISION_ENABLED` や `BREW_ENABLED` とは独立しています。
APIのDB接続には作成権限が必要ですが、ワーカーは初期化済みの監視テーブルにだけDML権限を付与します。
APIのスキーマ準備を先に完了してからワーカーを起動してください。
対象テーブルは `monitor_state`、`monitor_sources`、`monitor_events`、
`monitor_notifications`、`monitor_notification_attempts` の5件です。
接続先DBのCONNECT、対象スキーマのUSAGEと、この5テーブルの
SELECT / INSERT / UPDATE / DELETEだけを与え、既存の業務ロールを継承させないでください。

資格情報ディレクトリ内は `client.cert.pem` / `client.key.pem` が監査取得用、
`sender.cert.pem` / `sender.key.pem` が通知用です。
秘密鍵が既に root:root の `0600` で保管されていても、UID 65532 のワーカーが読める状態とは限りません。
**権限変更は別途承認して実施**し、専用GIDのみにディレクトリの参照（例：root:専用GID `0750`）と
必要なファイルの読み取り（例：root:専用GID `0640`）を許可してください。
world-readable化、ホストの秘密鍵ディレクトリ全体のマウント、API/webへの鍵の追加は行いません。
CAの更新手順と期限管理も必要です。ワーカーが証明書を自動発行・更新することはありません。

`app` ディレクトリで、設定と送信試験の承認がそろってから追加構成を使用します。
既存の `docker compose up -d` だけではこのワーカーは追加されません。

```text
docker compose -f docker-compose.yml -f docker-compose.monitor.yml --profile emergency-monitor up -d --build emergency-monitor
```

追加ファイルは明示列挙した環境変数だけを渡し、資格情報を読み取り専用でマウントします。
非root実行、読み取り専用ルートFS、capability削除、権限昇格禁止で稼働します。
管理画面の「緊急アカウント監視」で最終収集成功と通知履歴を確認してください。
画面の設定は参照専用で、秘密や有効化をブラウザーから変更する機能はありません。

停止するときは同じComposeファイル指定で `stop emergency-monitor` を実行します。
フラグだけ変更しても起動中のプロセスの環境は変わりません。
通知停止時のキュー扱いを確認し、意図せず過去の通知を大量再送しないようにしてください。
通知無効中に新たに収集したイベントには送信待ちを作成せず、後から有効化しても遡って通知を作成しません。
無効化前に作成済みの送信待ちは保存され、再有効化で再開します。保存済みの宛先は自動変更しません。
送信は最大8回まで試行し、恒久的な拒否はその時点で失敗にします。
失敗済みの履歴がある場合、資格情報を直しただけでその通知が再送されるわけではありません。
管理者による原因調査と個別の再送判断が必要です。この版には画面からの再送操作はありません。

#### 外部の停止監視

`GET /api/health/emergency-monitor` は個人情報を含まない簡易ヘルスを返します。
全収集元が新鮮で通知処理も劣化していない場合だけHTTP 200、それ以外は503です。
無効・未初期化・収集未完了も正常として扱いません。詳細と履歴は管理者専用の
`GET /api/admin/emergency-monitor` で確認します。
既存の `/api/health` が応答していても、監視ワーカーが正常とは限りません。
長時間の中断や継続カーソルの失効で過去の収集範囲が確認できない場合、その警告と期間開始を管理画面に残します。
現在の収集が復旧すれば最終収集成功は更新され、過去の警告と現在の鮮度は別々に表示します。
ヘルスの200は現在の収集・通知処理の状態であり、過去の未確認期間の解消を意味しません。

外部サービスに新しいヘルスの到達性、認証プロキシの扱い、HTTPステータスの監視を設定し、
実際のワーカー停止で異常を検出できることを確認してください。
同じホスト/DB/ネットワークの障害はワーカー自身では通知できません。
メール送信の受付後の不達も、このヘルスだけでは検知できません。

Power Automateフロー、Azure Monitorの課金リソースはこの構成では作成しません。
既存のEntraログ利用資格、Exchangeメールボックス、オンプレミスの容量・保守が前提で、
運用全体が無条件に無料という意味ではありません。

参考：[signIns v1.0](https://learn.microsoft.com/graph/api/signin-list?view=graph-rest-1.0)、
[Exchange Application RBAC](https://learn.microsoft.com/exchange/permissions-exo/application-rbac)、
[Teamsチャネルへのメール](https://support.microsoft.com/en-us/teams/teams-channels/send-an-email-to-a-channel-in-microsoft-teams)。

### JIT（特権ロールの一時付与）

**既定は無効です。** グローバル管理者や Power Platform 管理者などの Entra ディレクトリロールを、
管理者があらかじめ作成した「定義」に沿って申請・承認し、指定した時間だけ付与します
（Entra ID P2 / ID Governance の PIM に相当する機能を MOUNTAIN で提供するものです）。
画面はメニューの「特権ロール (JIT)」です。

#### 構成と安全策

| 構成要素 | 役割 |
| --- | --- |
| API（`app/jit/`） | 定義・申請・承認・監査の記録と画面。**ロールを変更できる資格情報は持たない** |
| jit-worker（`python -m app.jit.worker`） | 証明書認証の専用アプリでロールの付与・削除・照合を行う唯一の構成要素。公開ポートなし |
| 条件付きアクセス | 認証コンテキストでパスキー（フィッシング耐性のある認証）の再認証を毎回要求 |

1. **パスキー再認証**：申請・承認・定義の保存では、ブラウザーが認証コンテキスト（`JIT_AUTH_CONTEXT`）付きの
   トークンを取得し直します。API はトークンの `acrs` と発行からの経過時間（`JIT_STEP_UP_MAX_AGE_SECONDS`）を確認します。
2. **ワーカーによる独立した再検証**：API は再認証トークンを証跡として記録し、ワーカーが Entra の公開鍵で
   署名・テナント・クライアント・`acrs`・利用者・内容のハッシュ・一度きりの利用（`uti`）を検証します。
   定義は JIT 管理者グループのメンバーが保存したことを確認したうえで、**ワーカーだけが持つ鍵**で署名します。
   API や DB が不正に書き換えられても、署名のない定義・再認証のない申請や承認は付与されません。
   再認証ポリシーを確認できる前に取得された再認証は受け付けません。
   また、申請者・承認者・定義の作成者が直近 `JIT_RECENT_AUTH_HOURS`（既定 24 時間）以内にパスキー・
   Windows Hello for Business・証明書・一時アクセス パス (TAP) を追加していた場合は拒否し、警告します
   （同じ API 内にある Brew の TAP 発行資格情報を悪用し、本人になりすましてパスキーを登録する攻撃への対策）。
3. **対象と除外**：定義ごとの対象グループ（申請できる人）・承認者グループ・除外グループに加え、
   共通の除外グループ（`JIT_EXCLUDED_GROUP_ID`）と緊急用アカウント（`JIT_PROTECTED_USER_IDS`）を常に除外します。
   付与先は有効なメンバーユーザーだけで、スコープはテナント全体（`/`）に限ります。
4. **承認**：承認者グループのメンバーが承認します。自己承認は定義ごとに許可できます（少人数運用向け）。
   承認期限（`JIT_APPROVAL_TIMEOUT_MINUTES`）を過ぎた申請は無効になり、理由（10 文字以上）は必須です。
5. **時間**：定義ごとの既定・最大時間（上限 `JIT_MAX_MINUTES`、既定 8 時間）。付与した時点から数えます。
6. **重複防止**：同じ定義や重複するロールの申請は同時に 1 件だけです。常設の割り当てが既にある場合は
   付与を失敗扱いにし、既存の割り当てには触れません。
7. **削除**：期限・早期終了・JIT 管理者による取り消しで、**ワーカーが作成を記録した割り当てだけ**を削除します。
   削除に失敗すると再試行し、5 分を超えると警告します。定義で指定した場合は終了時にサインインセッションも失効させます。
8. **照合**：5 分ごとに、JIT 以外での削除と、監視対象ロール（グローバル管理者・特権ロール管理者・定義内のロール）への
   JIT 以外の割り当てを確認して警告します。各ロールの最初の確認時点の割り当ては「常設」として記録し、
   以降に増えたものを「新規」として警告します。Entra の割り当て ID はロールと利用者の組み合わせで決まるため、
   JIT で削除した後に同じ割り当てが再び現れた場合も（削除の失敗か JIT 以外の再割り当てかを区別できないため）
   自動では削除せず、警告だけを出します。
9. **監査と通知**：監査ログは直前の記録のハッシュを含む連鎖で保存し、画面で改ざんの有無を確認できます。
   申請・承認・付与・終了・警告は管理者宛てメールと Teams チャネルのメールアドレス、申請者本人へ通知します。

**制約**：ロール削除前に発行済みのトークンは、サービスによっては最大 1 時間程度有効なことがあります。
付与・削除の反映に数分かかることがあります。ワーカー停止中は付与も期限切れの削除も行われないため、
`GET /api/health/jit`（ワーカーが応答していれば 200、そうでなければ 503、無効時は 404）を外部から監視してください。
ワーカーは再認証の条件付きアクセスを 5 分ごとに確認し、要件を満たさない間は新しい付与を停止します（削除は継続）。

**残るリスク**：同じ API プロセスには Brew 用の資格情報（TAP 発行・認証方法の変更が可能）があります。
API が乗っ取られると、この資格情報で任意の利用者に TAP を発行してなりすますことができ、これは JIT に限らず
常設の管理者にも及ぶ既存のリスクです。JIT は直近の認証方法の追加を検出して拒否しますが、完全には防げません。
JIT の管理者・対象者・承認者と緊急用アカウントを**管理制限付き管理単位（Restricted Management AU）**に入れると、
テナント全体のアプリケーション権限ではそれらの利用者の認証方法・パスワードを変更できなくなります
（その利用者は Brew での復旧も使えなくなります。管理者をアカウント復旧の対象外にする Microsoft の推奨と同じ扱いです）。

#### Entra 側の準備

1. **認証コンテキスト**：Entra 管理センター →［保護］→［条件付きアクセス］→［認証コンテキスト］で新規作成します
   （例：名前「MOUNTAIN JIT 再認証」、ID `c1`、［アプリに公開する］をオン）。ID を `JIT_AUTH_CONTEXT` に設定します。
2. **条件付きアクセス ポリシー**（有効にする）：
   - ユーザー：すべてのユーザー。除外は緊急用アカウント（`JIT_PROTECTED_USER_IDS` に含めたもの）だけ
   - ターゲット リソース：認証コンテキスト（手順 1 の ID）
   - 許可：認証強度「フィッシングに強い MFA」（または FIDO2 / Windows Hello for Business / 多要素の証明書だけの
     カスタム強度）。ほかの許可コントロールと「いずれか」で組み合わせない
   - セッション：サインインの頻度「毎回」
   - 条件（プラットフォーム・場所・リスクなど）は指定しない

   ワーカーはこの条件を満たすポリシーが 1 件以上あることを確認します。ワーカーが確認を終えるまで
   （初回起動後 1 回目の処理まで）、定義の保存・申請・承認はできません。
3. **グループ**：JIT 管理者グループ（`JIT_ADMIN_GROUP_ID`）、定義で使う対象・承認者グループ、共通の除外グループ。
4. **ワーカー用アプリ**：シングルテナントの専用アプリ（SPA/API アプリとは別）を作成し、所有者を設定しません。
   本番ホストで生成した RSA 3072 ビット以上の鍵の証明書（キー使用法 `digitalSignature`、CA でないもの）だけを登録し、
   アプリケーション権限 `RoleManagement.ReadWrite.Directory`、`User.Read.All`、`GroupMember.Read.All`、
   `Policy.Read.All`、`UserAuthenticationMethod.Read.All` に管理者の同意を付与します。この資格情報はグローバル管理者を付与できる強い権限のため、
   秘密鍵をホスト外へ持ち出さず、ワーカー以外にマウントしないでください。
5. **API 側の資格情報**（`JIT_GRAPH_*`、未設定時は `BREW_GRAPH_*`）：グループ所属の確認に
   `GroupMember.Read.All`・`User.Read.All`、セッション失効を使う定義には `User.RevokeSessions.All`、
   通知には送信元メールボックスに限定した `Mail.Send`（Exchange Application RBAC）が必要です。

#### 設定値

| 環境変数 | 既定値 | 内容 |
| --- | --- | --- |
| `JIT_ENABLED` | `False` | API 側の有効化。`AUTH_MODE=entra` と以下の必須設定が必要 |
| `JIT_AUTH_CONTEXT` | `c1` | 再認証を要求する認証コンテキスト ID |
| `JIT_ADMIN_GROUP_ID` | 空（必須） | 定義の管理・監視・強制取り消しができるグループ |
| `JIT_EXCLUDED_GROUP_ID` | 空 | 常に申請できないグループ |
| `JIT_PROTECTED_USER_IDS` | 空 | 緊急用アカウントのオブジェクト ID（カンマ区切り） |
| `JIT_MAX_MINUTES` | `480` | 定義で指定できる最大時間の上限（15〜1440） |
| `JIT_APPROVAL_TIMEOUT_MINUTES` | `60` | 承認期限 |
| `JIT_STEP_UP_MAX_AGE_SECONDS` | `600` | 再認証から操作までの許容時間 |
| `JIT_RECENT_AUTH_HOURS` | `24` | この時間内にパスキー等や TAP を追加した利用者の再認証を拒否（0 で無効。推奨しない） |
| `JIT_GRAPH_CLIENT_ID` / `JIT_GRAPH_CLIENT_SECRET` | 空 | API 側の読み取り・通知用資格情報（空なら `BREW_GRAPH_*`） |
| `JIT_MAIL_FROM` | 空 | 送信元（空なら `BREW_MAIL_FROM`） |
| `JIT_NOTIFY_EMAIL_TO` / `JIT_NOTIFY_TEAMS_EMAIL_TO` | 空 | 管理者宛て・Teams チャネルのメールアドレス（カンマ区切り） |
| `JIT_WORKER_ENABLED` | `False` | ワーカーの有効化（無効時は何もせず待機） |
| `JIT_WORKER_ENVIRONMENT` | `disabled` | 稼働時は `production` |
| `JIT_WORKER_DATABASE_URL` | 空 | JIT テーブル専用の PostgreSQL ログイン |
| `JIT_WORKER_CLIENT_ID` | 空 | ワーカー用アプリのクライアント ID |
| `JIT_WORKER_HOST_CREDENTIALS_DIR` | `/etc/mountain-jit-worker/credentials` | 証明書・秘密鍵・署名鍵のホスト上のディレクトリ |
| `JIT_WORKER_UID` / `JIT_WORKER_GID` | `65531` | ワーカーの実行 UID/GID（この用途専用） |
| `JIT_WORKER_IMAGE` | `mountain-jit-worker:local` | ワーカーのイメージ名 |

テナント ID・API/SPA のクライアント ID・認証コンテキスト・グループ・時間の設定は、Compose が API と同じ値をワーカーへ渡します。
`MOCK_RESET_ENABLED=True` の環境（DF）では、毎日の初期化で JIT の記録が消えるため JIT は有効になりません。

#### 展開と停止

1. API を `JIT_ENABLED=True` で起動すると、既存 DB に `jit_` で始まる 11 テーブルを作成します（冪等）。
2. ワーカー用の DB ログインを作成し、`jit_definitions`・`jit_definition_versions`・`jit_evidence`・`jit_requests`・
   `jit_assignments`・`jit_audit`・`jit_outbox`・`jit_alerts`・`jit_role_catalog`・`jit_standing`・`jit_worker_state`
   に `SELECT, INSERT, UPDATE` だけを付与します（DELETE・DDL・業務テーブルへの権限は付与しない）。
3. 資格情報ディレクトリ（例：`root:65531` の `0750`）に `client.cert.pem`・`client.key.pem`・`attestation.key`
   （32 バイト以上の乱数の Base64）を置き、ファイルは `root:65531` の `0640` にします。
   `attestation.key` を変えると既存の定義の署名が無効になり、定義の保存し直しが必要です。
4. `app` ディレクトリで次を実行します。既存の `docker compose up -d` だけではワーカーは起動しません。

   ```text
   docker compose -f docker-compose.yml -f docker-compose.jit.yml --profile jit-worker up -d jit-worker
   ```

   ワーカーは非 root・読み取り専用ルート FS・capability 削除・権限昇格禁止で動作し、`JIT_WORKER_*` だけを受け取ります。
   同時に 2 つ起動しても DB のロックで 1 つだけが動作します。
5. 停止は同じ指定で `stop jit-worker`。停止中は期限切れのロールも削除されない点に注意してください。

#### 運用

- 利用者：「特権ロール (JIT)」→ 定義を選んで時間と理由を入力 → パスキーで確認 → 承認後に付与 →
  作業後は［早期終了］。付与・終了はメールでも通知されます。
- JIT 管理者：［定義］で作成・変更（保存時にパスキー再認証）。変更すると承認待ち・付与待ちの申請は取り消されます。
  ［監視］でワーカー・再認証ポリシー・警告・付与中の権限・常設の割り当てを確認し、［履歴・監査］で履歴と改ざん検知を確認します。
- 常設の割り当ての削減：JIT で必要なロールを取得できることを確認してから、緊急用アカウント以外の常設割り当てを
  段階的に削除します。削除すると［監視］の常設一覧から消え、監査ログに記録されます。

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
