#!/usr/bin/env python3
"""gg/ の CSA棋譜を Cloudflare R2 にアップロードする。

このリポジトリは公開されているため、事故で秘密情報や無関係なファイルを
アップしないよう、アップ対象を「gg/ 直下の *.csa」に限定している(ホワイトリスト)。
サブディレクトリ・隠しファイル・.csa 以外の拡張子はすべて除外する。

使い方:
    python upload_r2.py --dry-run   # 何がどのキーに上がるか確認(通信・認証情報なし)
    python upload_r2.py             # 実際にアップロード
    python upload_r2.py --skip-existing   # R2 に既にあるファイルはスキップ

必要な環境変数(.env.local に記載):
    R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY,
    R2_BUCKET_NAME, R2_PUBLIC_URL

デフォルトのアップロード先キー: kifu/2026/<ファイル名>
"""

import argparse
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# アップ対象はこの拡張子のみ(公開リポジトリでの誤アップ防止)
ALLOWED_EXTENSIONS = {".csa"}

# CSA は昇順連番のプレーンテキスト。ブラウザで開けるよう text/plain 扱いにする
CONTENT_TYPE = "text/plain; charset=utf-8"

REQUIRED_ENV = [
    "R2_ACCOUNT_ID",
    "R2_ACCESS_KEY_ID",
    "R2_SECRET_ACCESS_KEY",
    "R2_BUCKET_NAME",
    "R2_PUBLIC_URL",
]


def load_env(path: Path) -> dict:
    """.env.local を最小限パースする(KEY=VALUE、# コメント、前後クオート対応)。

    python-dotenv に依存しないので、--dry-run は追加パッケージなしで動く。
    """
    env = {}
    if not path.exists():
        return env
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            # クオート付きの値はそのまま(中の # も保持)
            value = value[1:-1]
        else:
            # 非クオートの値は「空白+#」以降を行末インラインコメントとして除去
            for i, ch in enumerate(value):
                if ch == "#" and i > 0 and value[i - 1] in " \t":
                    value = value[:i]
                    break
            value = value.strip()
        env[key] = value
    return env


def collect_files(src: Path):
    """gg/ 直下の *.csa だけを集める。対象外は理由付きで返す。"""
    targets, skipped = [], []
    for entry in sorted(src.iterdir()):
        if entry.is_dir():
            skipped.append((entry.name, "ディレクトリ"))
            continue
        if entry.name.startswith("."):
            skipped.append((entry.name, "隠しファイル"))
            continue
        if entry.suffix.lower() not in ALLOWED_EXTENSIONS:
            skipped.append((entry.name, f"対象外拡張子({entry.suffix or '拡張子なし'})"))
            continue
        targets.append(entry)
    return targets, skipped


def build_client(env: dict):
    import boto3
    from botocore.config import Config

    endpoint = f"https://{env['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com"
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=env["R2_ACCESS_KEY_ID"],
        aws_secret_access_key=env["R2_SECRET_ACCESS_KEY"],
        region_name="auto",
        config=Config(signature_version="s3v4", retries={"max_attempts": 3, "mode": "standard"}),
    )


def object_exists(client, bucket: str, key: str) -> bool:
    from botocore.exceptions import ClientError

    try:
        client.head_object(Bucket=bucket, Key=key)
        return True
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
            return False
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description="gg/ の CSA棋譜を Cloudflare R2 にアップロード")
    parser.add_argument("--source", default="gg", help="アップロード元フォルダ(既定: gg)")
    parser.add_argument("--prefix", default="kifu/2026/", help="R2上のキー接頭辞(既定: kifu/2026/)")
    parser.add_argument("--env-file", default=".env.local", help="環境変数ファイル(既定: .env.local)")
    parser.add_argument("--workers", type=int, default=8, help="並列アップロード数(既定: 8)")
    parser.add_argument("--dry-run", action="store_true", help="アップせず対象一覧のみ表示")
    parser.add_argument("--skip-existing", action="store_true", help="R2に既にあるキーはスキップ")
    args = parser.parse_args()

    src = Path(args.source)
    if not src.is_dir():
        print(f"エラー: アップロード元フォルダが見つかりません: {src}", file=sys.stderr)
        return 1

    prefix = args.prefix.strip("/") + "/" if args.prefix.strip("/") else ""

    targets, skipped = collect_files(src)
    if skipped:
        print(f"[除外] 対象外の項目 {len(skipped)} 件:")
        for name, reason in skipped[:20]:
            print(f"  - {name} ({reason})")
        if len(skipped) > 20:
            print(f"  ... 他 {len(skipped) - 20} 件")

    if not targets:
        print("アップロード対象の .csa ファイルがありません。")
        return 0

    print(f"[対象] {src}/*.csa: {len(targets)} 件 → キー接頭辞 '{prefix}'")

    if args.dry_run:
        print("\n--dry-run: 実際のアップロードは行いません。先頭5件のキー例:")
        for f in targets[:5]:
            print(f"  {f.name} -> {prefix}{f.name}")
        if len(targets) > 5:
            print(f"  ... 他 {len(targets) - 5} 件")
        return 0

    env = load_env(Path(args.env_file))
    missing = [k for k in REQUIRED_ENV if not env.get(k)]
    if missing:
        print(f"エラー: 環境変数が不足しています: {', '.join(missing)}", file=sys.stderr)
        print(f"  {args.env_file} を確認してください。", file=sys.stderr)
        return 1

    try:
        client = build_client(env)
    except ImportError:
        print("エラー: boto3 が未インストールです。`pip install -r requirements-r2.txt` を実行してください。", file=sys.stderr)
        return 1

    bucket = env["R2_BUCKET_NAME"]

    def upload_one(path: Path):
        key = f"{prefix}{path.name}"
        if args.skip_existing and object_exists(client, bucket, key):
            return ("skip", path.name, key)
        client.upload_file(
            str(path), bucket, key,
            ExtraArgs={"ContentType": CONTENT_TYPE},
        )
        return ("ok", path.name, key)

    uploaded = skipped_existing = failed = 0
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(upload_one, f): f for f in targets}
        done = 0
        for fut in as_completed(futures):
            done += 1
            path = futures[fut]
            try:
                status, name, key = fut.result()
                if status == "ok":
                    uploaded += 1
                else:
                    skipped_existing += 1
            except Exception as e:  # noqa: BLE001 - 個別失敗は続行して最後に集計
                failed += 1
                print(f"  [失敗] {path.name}: {e}", file=sys.stderr)
            if done % 200 == 0 or done == len(targets):
                print(f"  進捗 {done}/{len(targets)} (up={uploaded} skip={skipped_existing} fail={failed})")

    print(f"\n完了: アップロード {uploaded} / スキップ {skipped_existing} / 失敗 {failed}")
    if uploaded and env.get("R2_PUBLIC_URL"):
        base = env["R2_PUBLIC_URL"].rstrip("/")
        print(f"公開URL例: {base}/{prefix}{targets[0].name}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
