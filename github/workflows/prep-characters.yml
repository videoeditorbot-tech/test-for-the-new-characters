# تجهيز الشخصيات تلقائياً على GitHub (من غير ما تشغّل أي حاجة على جهازك).
# الاستخدام من التابلت:
#   1) افتح الريبو > مجلد raw > Add file > Upload files، وارفع صور الشخصيات والخلفيات بأسماء زي: hero_neutral.png  hero--prison_neutral.jpg (زي)  bg_forest_day.jpg (خلفية)
#      (أو ارفع ZIP واحد فيه الصور). 2) Commit changes.
#   3) استنى دقيقة: الـ Action بيشيل الخلفية ويوحّد المقاس ويحط الناتج في assets/characters ويمسح raw.
#   4) السيرفر بيسحب التحديث (Restart/Deploy من لوحة الاستضافة).
# تشغيل يدوي بإعدادات مختلفة: تبويب Actions > Prep characters > Run workflow.
name: Prep characters

on:
  push:
    paths:
      - "raw/**"
  workflow_dispatch:
    inputs:
      tol:
        description: "حساسية إزالة الخلفية (ارفعها لو فضلت هالة، قلّلها لو أكلت من الشخصية)"
        default: "40"
      holes:
        description: "شيل الخلفية المحبوسة بين الدراع والجسم (true/false)"
        default: "false"
      size:
        description: "مقاس الإخراج"
        default: "500x860"
      colors:
        description: "عدد ألوان الضغط (0 = بدون ضغط)"
        default: "256"

permissions:
  contents: write

concurrency:
  group: prep-characters
  cancel-in-progress: false

jobs:
  prep:
    if: github.actor != 'github-actions[bot]'
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4

      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"

      - name: Install Pillow
        run: pip install pillow

      - name: Unzip any uploaded ZIPs in raw/
        run: |
          mkdir -p raw
          shopt -s nullglob
          for z in raw/*.zip; do unzip -oq "$z" -d raw && rm "$z"; done

      - name: Process characters
        env:
          TOL: ${{ inputs.tol || '40' }}
          HOLES: ${{ inputs.holes || 'false' }}
          SIZE: ${{ inputs.size || '500x860' }}
          COLORS: ${{ inputs.colors || '256' }}
        run: |
          FLAGS=""
          if [ "$HOLES" = "true" ]; then FLAGS="--holes"; fi
          python tools/prep_characters.py raw -o assets/characters --bg-out assets/backgrounds \
            --tol "$TOL" --size "$SIZE" --colors "$COLORS" $FLAGS | tee prep.log
          { echo '```'; cat prep.log; echo '```'; } >> "$GITHUB_STEP_SUMMARY"
          du -sh assets/characters assets/backgrounds | tee -a "$GITHUB_STEP_SUMMARY"

      - name: Commit results and clean raw/
        run: |
          find raw -type f ! -name .gitkeep -delete
          touch raw/.gitkeep
          git config user.name "github-actions[bot]"
          git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
          git add -A assets/characters assets/backgrounds raw
          if git diff --cached --quiet; then echo "no changes"; exit 0; fi
          git commit -m "Prep characters (auto) [skip ci]"
          git push
