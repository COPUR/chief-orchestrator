#!/usr/bin/env bash set -euo pipefail
# .cursor/rules/*.mdc dosyalarını tek kaynak (Single Source of Truth) olarak alır,
# Claude Code için CLAUDE.md ve .claude/rules/*.md formatına dönüştürür.
CURSOR_DIR=".cursor/rules" CLAUDE_DIR=".claude/rules" CLAUDE_ROOT="CLAUDE.md"
mkdir -p "$CLAUDE_DIR"
# 1. 00-core-governance.mdc -> CLAUDE.md
if [[ -f "CURSOR_DIR/00-core-governance.mdc" ]]; then awk 'BEGIN{fm=0} /^---/{fm++; next} fm>=2{print}' "CLAUDE_ROOT" cat << 'EOF' >> "$CLAUDE_ROOT"
## Zorunlu Doğrulama Kapıları (CI & Self-Check)
- Java / Spring Boot: ./mvnw test (ArchUnit sınır/DTO testleri + Checkstyle dahil)
- Go: go vet ./... && go test -race ./... && golangci-lint run
- Python / FastAPI: ruff check . && pytest
- Rust / Axum: cargo clippy -- -D warnings && cargo test EOF fi
# 2. Glob modüllerini .claude/rules/*.md (paths: frontmatter) olarak dönüştür
for src in "src" .mdc)" dest="CLAUDE_DIR/{base}.md"
awk ' /^---src" > "$dest" done
echo "AI kuralları senkronize edildi: $CURSOR_DIR -> $CLAUDE_ROOT & $CLAUDE_DIR/"
