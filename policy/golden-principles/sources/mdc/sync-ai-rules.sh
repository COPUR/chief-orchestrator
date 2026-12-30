#!/usr/bin/env bash
# scripts/sync-ai-rules.sh
# .cursor/rules/*.mdc dosyalarını Claude Code (.claude/rules/*.md ve CLAUDE.md) formatına dönüştürür.
set -euo pipefail

CURSOR_DIR=".cursor/rules"
CLAUDE_RULES_DIR=".claude/rules"
mkdir -p "$CLAUDE_RULES_DIR"

# 1) 00-core-governance.mdc -> CLAUDE.md (frontmatter temizlenerek ve doğrulama komutlarıyla)
awk 'BEGIN{fm=0} /^---$/{fm++; next} fm>=2{print}' "$CURSOR_DIR/00-core-governance.mdc" > CLAUDE.md
cat << 'EOF' >> CLAUDE.md

## Standart Doğrulama Komutları
- **Java / Spring Boot:** `./mvnw test` (ArchUnit + Integration)
- **Go:** `go test -race ./... && go vet ./... && golangci-lint run`
- **Python / FastAPI:** `ruff check . && mypy . && pytest`
- **Rust / Axum:** `cargo clippy --all-targets -- -D warnings && cargo test`
- **Secret Taraması:** `gitleaks detect --source .`

Alan bazlı detaylı kurallar `.claude/rules/*.md` altında dosya yolu (`paths`) eşleşmesiyle otomatik yüklenir.
EOF

# 2) Domain *.mdc -> .claude/rules/*.md (globs: -> paths: dönüşümü)
for mdc in "$CURSOR_DIR"/[1-9]*.mdc; do
  base="$(basename "$mdc" .mdc)"
  out="$CLAUDE_RULES_DIR/${base}.md"

  awk '
    BEGIN { in_fm=0; in_globs=0 }
    /^---$/ {
      in_fm++
      print "---"
      next
    }
    in_fm == 1 {
      if ($0 ~ /^globs:/) {
        print "paths:"
        in_globs=1
        next
      }
      if (in_globs == 1 && $0 ~ /^[[:space:]]*-[[:space:]]*/) {
        print $0
        next
      }
      in_globs=0
      next
    }
    { print }
  ' "$mdc" > "$out"
done

echo "Senkronizasyon tamamlandı: CLAUDE.md ve $CLAUDE_RULES_DIR/*.md güncellendi."
