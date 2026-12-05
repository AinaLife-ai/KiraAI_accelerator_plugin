#!/bin/sh
# 同一套测试，跑多个 KiraAI 框架版本；不再为每个版本复制测试文件。
#
# 用法：
#   sh run_matrix.sh /path/to/fw-3.2.0 /path/to/fw-3.3.0 /path/to/fw-3.4.0 /path/to/fw-3.4.1
#
# 每个版本都跑完整 run_tests.sh；任何一项失败/跳过都算矩阵失败（不伪造全绿）。
set -eu
cd "$(dirname "$0")"

if [ "$#" -eq 0 ]; then
    echo "用法: sh run_matrix.sh <KiraAI 3.2+ 源码目录> [...]"
    exit 2
fi

fail=0
ran=0
for fw in "$@"; do
    ran=$((ran + 1))
    name=$(basename "$fw")
    log="/tmp/accel_matrix_${name}.log"
    printf '\n════ 框架矩阵：%s ════\n' "$fw"
    if KIRA_FW="$fw" sh run_tests.sh >"$log" 2>&1; then
        if grep -q '\[SKIP\]' "$log"; then
            echo "❌ $name：出现 [SKIP]，矩阵不认这个绿"
            grep -E '\[SKIP\]' "$log" | head -5
            fail=$((fail + 1))
        else
            echo "✅ $name：全量通过（无跳过）"
        fi
    else
        echo "❌ $name：失败"
        tail -16 "$log"
        fail=$((fail + 1))
    fi
done

printf '\n════════════════════════════\n'
if [ "$fail" -eq 0 ]; then
    echo "🎉 框架矩阵全部通过（$ran 个版本，同一套测试）"
else
    echo "❌ 框架矩阵有 $fail 个版本失败"
    exit 1
fi
