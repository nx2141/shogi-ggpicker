#!/usr/bin/env python3
"""shogi-ggpicker: CSA棋譜をふるいにかけ、良いゲーム(gg)を gg/ フォルダに仕分ける。

使い方:
    python ggpicker.py              # source/ を判定して gg/ にコピー
    python ggpicker.py --move       # コピーではなく移動する
    python ggpicker.py --dry-run    # 実際には配置せず判定結果だけ表示

判定基準(すべてCLIオプションで調整可能):
    1. 手数           : min-moves(80) 未満 / max-moves(400) 超は除外
    2. 終局種別       : 投了(toryo)のみgg。入玉宣言勝ち・千日手・
                        連続王手の千日手・反則・打ち歩詰め・時間切れ・
                        異常終了・最大手数到達は除外
    3. レーティング差 : 差が max-rating-diff(200) 超は除外
    4. 最低レート     : 両者のレートが min-rating(4000) 以上であること。
                        レート不明のファイルも除外
       ※対抗形(居飛車vs振り飛車)は強いAIほど出にくいため、3・4を
         furi-max-rating-diff(300) / furi-min-rating(3500) に緩める。
         振り飛車 = 40手以内に初期位置の飛車が自陣の段で5筋より左
         (中飛車含む)へ動いたもの。相振り飛車は緩めない
    5. 評価値カバレッジ: 評価値付きの手が min-eval-coverage(50%) 未満の棋譜は
                        品質検証不能として除外
    6. 接戦の持続     : 評価値(floodgateでは先手視点で統一)が±800を超えて
                        戻らなくなる「決着点」が decisive-move(90)手より前の
                        対局は、序中盤で潰れた一方的ゲームとして除外
    7. 大ポカなし     : 互角圏(±1500未満)から同一プレイヤーの評価値が1手で
                        max-swing(800) 以上ジャンプした対局は、ブランダーで
                        決まった質の低いゲームとして除外
    8. ウロウロなし   : 同じ駒が自分の手番で同じ2マスを連続往復した手数
                        (A→B,B→A,A→B で3)が max-shuffle(3) 以上の対局は、
                        手待ちが続く退屈なゲームとして除外
    9. 重複除外       : 同一ペアが同一の序盤(24手)をなぞった対局は
                        最初の1局だけ採用 (--no-dedup で無効化)
"""

import argparse
import csv
import re
import shutil
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# gg とみなす終局種別(入玉宣言勝ちは別ゲー扱いで除外)
GOOD_RESULTS = {"toryo"}

# %マーカーしか無いファイル用のフォールバック対応表
MARKER_TO_RESULT = {
    "%TORYO": "toryo",
    "%KACHI": "kachi",
    "%SENNICHITE": "sennichite",
    "%OUTE_SENNICHITE": "oute_sennichite",
    "%TIME_UP": "time up",
    "%ILLEGAL_MOVE": "illegal move",
    "%ILLEGAL_ACTION": "illegal move",
    "%CHUDAN": "abnormal",
    "%JISHOGI": "max_moves",
    "%HIKIWAKE": "sennichite",
    "%ERROR": "abnormal",
}

MOVE_RE = re.compile(r"^([+-])\d{4}[A-Z]{2}")
RATE_RE = re.compile(r"^'(black|white)_rate:.*:([\d.]+)\s*$")
EVAL_RE = re.compile(r"^'\*\*\s+(-?\d+)(\s+\S+)?")

DEDUP_PREFIX_MOVES = 24  # 重複判定に使う序盤の手数
FURI_DETECT_MOVES = 40   # 振り飛車判定に使う序盤の手数
STYLE_NAMES = {"ibisha": "相居飛車", "taikou": "対抗形", "aifuri": "相振り"}


def parse_csa(path):
    """CSAファイルを1パスで読み、判定に必要な情報だけ抜き出す。

    評価値('**コメント)は floodgate では先手視点で統一されている。
    '** 0 でPVが無い行は不読(定跡等)のプレースホルダなので無視する。
    """
    info = {
        "moves": 0,
        "result": None,          # 'summary:xxx の終局種別
        "black_rate": None,
        "white_rate": None,
        "evals": [],             # (手数, 手番'+'/'-', 評価値) 実評価のみ
        "players": ["", ""],
        "opening": [],           # 重複判定用の序盤の指し手
        "max_shuffle": 1,        # 同じ駒の連続往復の最長手数
        "style": "ibisha",       # 戦型: ibisha(相居飛車) / taikou(対抗形) / aifuri(相振り)
    }
    marker_result = None
    mover = None
    last_move = {}               # 手番ごとの直前の (移動元, 移動先, 駒)
    shuffle_run = {"+": 1, "-": 1}
    rook_sq = {"+": "28", "-": "82"}  # 初期位置から追跡している飛車の位置
    furi = {"+": False, "-": False}

    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            c = line[0] if line else ""
            if c in "+-":
                m = MOVE_RE.match(line)
                if m:
                    info["moves"] += 1
                    mover = m.group(1)
                    frm, to, piece = line[1:3], line[3:5], line[5:7]
                    # 自分の直前の手をそのまま戻した手なら往復が続いている
                    if frm != "00" and last_move.get(mover) == (to, frm, piece):
                        shuffle_run[mover] += 1
                        if shuffle_run[mover] > info["max_shuffle"]:
                            info["max_shuffle"] = shuffle_run[mover]
                    else:
                        shuffle_run[mover] = 1
                    last_move[mover] = (frm, to, piece)
                    # 序盤に飛車が自陣の段で5筋より左(中飛車含む)へ動いたら振り飛車
                    if info["moves"] <= FURI_DETECT_MOVES:
                        other = "-" if mover == "+" else "+"
                        if rook_sq[other] == to:
                            rook_sq[other] = None  # 飛車が取られた
                        if piece == "HI" and frm == rook_sq[mover]:
                            rook_sq[mover] = to
                            file, rank = int(to[0]), int(to[1])
                            if (mover == "+" and rank == 8 and file >= 5) or \
                               (mover == "-" and rank == 2 and file <= 5):
                                furi[mover] = True
                    if len(info["opening"]) < DEDUP_PREFIX_MOVES:
                        info["opening"].append(line.strip())
            elif c == "'":
                if line.startswith("'**"):
                    m = EVAL_RE.match(line)
                    if m and mover and (m.group(2) or m.group(1) != "0"):
                        info["evals"].append((info["moves"], mover, int(m.group(1))))
                elif line.startswith("'summary:"):
                    # 例: 'summary:illegal kachi:foo win:bar lose
                    parts = line.strip().split(":")
                    if len(parts) >= 2:
                        info["result"] = parts[1]
                else:
                    m = RATE_RE.match(line)
                    if m:
                        info[m.group(1) + "_rate"] = float(m.group(2))
            elif c == "%":
                marker_result = MARKER_TO_RESULT.get(line.strip(), marker_result)
            elif line.startswith("N+"):
                info["players"][0] = line.strip()[2:]
            elif line.startswith("N-"):
                info["players"][1] = line.strip()[2:]

    if info["result"] is None:
        info["result"] = marker_result or "unknown"
    if furi["+"] and furi["-"]:
        info["style"] = "aifuri"
    elif furi["+"] or furi["-"]:
        info["style"] = "taikou"
    return info


def decisive_move(evals, total_moves, decided_eval=800, back_eval=400):
    """大勢が決した手数を返す。|評価値|がdecided_eval以上になり、
    以後back_eval未満に戻らなくなった最初の手。決着しない場合は総手数。"""
    last_close = 0
    for mn, _, v in evals:
        if abs(v) < back_eval:
            last_close = mn
    for mn, _, v in evals:
        if abs(v) >= decided_eval and mn > last_close:
            return mn
    return total_moves


def max_contested_swing(evals, contested=1500):
    """互角圏(|前回評価|<contested)からの、同一プレイヤーの連続する
    評価値間の最大ジャンプ幅。大ポカ(ブランダー)検出用。"""
    prev = {}
    mx = 0
    for _, mv, v in evals:
        if mv in prev and abs(prev[mv]) < contested:
            d = abs(v - prev[mv])
            if d > mx:
                mx = d
        prev[mv] = v
    return mx


def judge(info, args, seen_openings):
    """(is_gg, 理由) を返す。"""
    if info["result"] not in GOOD_RESULTS:
        return False, f"result:{info['result']}"
    if info["moves"] < args.min_moves:
        return False, f"too_short({info['moves']})"
    if args.max_moves and info["moves"] > args.max_moves:
        return False, f"too_long({info['moves']})"
    br, wr = info["black_rate"], info["white_rate"]
    # 対抗形は強いAIほど出にくいので、レート条件を緩めて出現頻度を上げる
    if info["style"] == "taikou":
        max_rating_diff, min_rating = args.furi_max_rating_diff, args.furi_min_rating
    else:
        max_rating_diff, min_rating = args.max_rating_diff, args.min_rating
    if max_rating_diff and br is not None and wr is not None:
        if abs(br - wr) > max_rating_diff:
            return False, f"rating_diff({abs(br - wr):.0f})"
    if min_rating:
        if br is None or wr is None:
            return False, "no_rating"
        if min(br, wr) < min_rating:
            return False, f"low_rating({min(br, wr):.0f})"

    evals = info["evals"]
    if args.min_eval_coverage:
        cov = len(evals) / info["moves"] if info["moves"] else 0
        if cov < args.min_eval_coverage:
            return False, f"low_eval_coverage({cov:.2f})"
    if args.decisive_move:
        dm = decisive_move(evals, info["moves"])
        if dm < args.decisive_move:
            return False, f"early_decided(move {dm})"
    if args.max_swing:
        sw = max_contested_swing(evals)
        if sw >= args.max_swing:
            return False, f"blunder_swing({sw})"
    if args.max_shuffle and info["max_shuffle"] >= args.max_shuffle:
        return False, f"shuffle({info['max_shuffle']})"

    if args.dedup:
        key = (info["players"][0], info["players"][1], tuple(info["opening"]))
        if key in seen_openings:
            return False, "dup_opening"
        seen_openings.add(key)
    return True, "gg"


def main():
    ap = argparse.ArgumentParser(description="CSA棋譜から良いゲームをgg/に仕分ける")
    ap.add_argument("--source", default="source", help="入力フォルダ (default: source)")
    ap.add_argument("--dest", default="gg", help="出力フォルダ (default: gg)")
    ap.add_argument("--move", action="store_true", help="コピーではなく移動する")
    ap.add_argument("--dry-run", action="store_true", help="配置せず判定のみ")
    ap.add_argument("--min-moves", type=int, default=80, help="最小手数 (default: 80)")
    ap.add_argument("--max-moves", type=int, default=400,
                    help="最大手数。0で無効 (default: 400)")
    ap.add_argument("--max-rating-diff", type=float, default=200,
                    help="許容レート差。0で無効 (default: 200)")
    ap.add_argument("--min-rating", type=float, default=4000,
                    help="両者の最低レート。0で無効 (default: 4000)")
    ap.add_argument("--furi-max-rating-diff", type=float, default=300,
                    help="対抗形(居飛車vs振り飛車)の許容レート差。0で無効 (default: 300)")
    ap.add_argument("--furi-min-rating", type=float, default=3500,
                    help="対抗形(居飛車vs振り飛車)の両者の最低レート。0で無効 (default: 3500)")
    ap.add_argument("--min-eval-coverage", type=float, default=0.5,
                    help="評価値が付いている手の最低割合。0で無効 (default: 0.5)")
    ap.add_argument("--decisive-move", type=int, default=90,
                    help="この手数より前に大勢(評価値±800)が決した対局を除外。"
                         "0で無効 (default: 90)")
    ap.add_argument("--max-swing", type=int, default=800,
                    help="互角圏からの1手での評価値ジャンプ(大ポカ)の許容幅。"
                         "0で無効 (default: 800)")
    ap.add_argument("--max-shuffle", type=int, default=3,
                    help="同じ駒が自分の手番で同じ2マスを連続往復した手数"
                         "(A→B,B→A,A→Bで3)がこれ以上の対局を除外。"
                         "0で無効 (default: 3)")
    ap.add_argument("--no-dedup", dest="dedup", action="store_false",
                    help="同一ペア・同一序盤の重複除外を無効化")
    ap.add_argument("--report", default="ggpicker_report.csv",
                    help="判定結果CSVの出力先。'none'で出力しない")
    args = ap.parse_args()

    base = Path(__file__).resolve().parent
    src_dir = (base / args.source) if not Path(args.source).is_absolute() else Path(args.source)
    dst_dir = (base / args.dest) if not Path(args.dest).is_absolute() else Path(args.dest)

    files = sorted(src_dir.glob("*.csa"))
    if not files:
        print(f"CSAファイルが見つかりません: {src_dir}")
        sys.exit(1)
    if not args.dry_run:
        dst_dir.mkdir(exist_ok=True)
        # 連番を毎回1から振り直すため、既存の出力(連番csa)を掃除しておく
        for old in dst_dir.glob("*.csa"):
            old.unlink()

    report_rows = []
    stats = {}
    seen_openings = set()
    picked = 0
    picked_styles = {}
    total = len(files)

    for i, path in enumerate(files, 1):
        try:
            info = parse_csa(path)
            is_gg, reason = judge(info, args, seen_openings)
        except OSError as e:
            is_gg, reason = False, f"read_error({e})"
            info = {"moves": 0, "result": "?", "black_rate": None, "white_rate": None,
                    "max_shuffle": "", "style": ""}

        key = "gg" if is_gg else reason.split("(")[0]
        stats[key] = stats.get(key, 0) + 1

        out_name = ""
        if is_gg:
            picked += 1
            picked_styles[info["style"]] = picked_styles.get(info["style"], 0) + 1
            out_name = f"{picked}.csa"  # 連番ファイル名 (1.csa, 2.csa, ...)
            if not args.dry_run:
                dest = dst_dir / out_name
                if args.move:
                    shutil.move(str(path), dest)
                else:
                    shutil.copy2(path, dest)

        if args.report != "none":
            report_rows.append([
                path.name, out_name, "gg" if is_gg else "reject", reason,
                info["moves"], info["result"],
                info["black_rate"] or "", info["white_rate"] or "",
                info["max_shuffle"], info["style"],
            ])

        if i % 5000 == 0 or i == total:
            print(f"\r{i}/{total} 処理済み (gg: {picked})", end="", flush=True)

    print()

    if args.report != "none":
        report_path = base / args.report
        with open(report_path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["file", "output", "verdict", "reason", "moves", "result",
                        "black_rate", "white_rate", "max_shuffle", "style"])
            w.writerows(report_rows)
        print(f"判定結果CSV: {report_path}")

    print()
    print(f"=== 結果 ({'dry-run' if args.dry_run else '移動' if args.move else 'コピー'}) ===")
    print(f"対象: {total} 件 / gg: {picked} 件 ({picked / total * 100:.1f}%)"
          + ("" if args.dry_run else f" -> {args.dest}/1.csa .. {args.dest}/{picked}.csa"))
    print("  戦型: " + " / ".join(f"{STYLE_NAMES[k]} {picked_styles.get(k, 0)}" for k in STYLE_NAMES))
    print("--- 内訳 ---")
    for key, n in sorted(stats.items(), key=lambda kv: -kv[1]):
        print(f"  {key:<28} {n:>7}")


if __name__ == "__main__":
    main()
