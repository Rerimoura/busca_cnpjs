# -*- coding: utf-8 -*-
"""
Regera os arquivos estabelecimentos_mg_part*.parquet a partir de
estabelecimentos.parquet (atualizado mensalmente pela Receita).

Uso:
    python atualizar_estabelecimentos_mg.py
"""

import duckdb
import glob
import os
import tempfile
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

ESTABELECIMENTOS_PATH = os.path.join(BASE_DIR, 'estabelecimentos.parquet')
EMPRESAS_PATH = os.path.join(BASE_DIR, 'empresas.parquet')

NUM_PARTS = 3          # GitHub free tier rejeita arquivos acima de 100MB
COMPRESSION_LEVEL = 19  # ZSTD: acima disso o ganho de tamanho é marginal
MAX_SIZE_MB = 95        # margem de segurança abaixo do limite de 100MB do GitHub


def gerar_estabelecimentos_mg(
    estab_path=ESTABELECIMENTOS_PATH,
    empresas_path=EMPRESAS_PATH,
    output_dir=BASE_DIR,
    num_parts=NUM_PARTS,
):
    """Filtra os estabelecimentos de MG, monta o CNPJ (14 dígitos), junta a
    razão social de empresas.parquet e divide o resultado em `num_parts`
    arquivos estabelecimentos_mg_part{N}.parquet."""

    if not os.path.exists(estab_path):
        raise FileNotFoundError(f"Arquivo fonte não encontrado: {estab_path}")
    if not os.path.exists(empresas_path):
        raise FileNotFoundError(f"Arquivo fonte não encontrado: {empresas_path}")

    print("Regerando arquivos de estabelecimentos de MG...")
    start = time.time()

    # As partes novas são escritas em arquivos .tmp e só substituem as antigas
    # no final; se algo falhar no meio, os arquivos atuais continuam intactos.
    tmp_paths = []
    con = duckdb.connect(database=':memory:')
    try:
        # As bases completas da Receita não cabem em memória num join direto:
        # deixa o DuckDB descarregar em disco (fora do OneDrive) se precisar.
        spill_dir = os.path.join(tempfile.gettempdir(), 'duckdb_estab_mg')
        con.execute(f"SET temp_directory = '{spill_dir}'")
        con.execute("SET memory_limit = '12GB'")
        con.execute("SET threads = 4")

        # 1) Só os estabelecimentos de MG (~8M linhas) e só as colunas usadas.
        con.execute(f"""
            CREATE TEMP TABLE estab_mg AS
            SELECT
                CAST(cnpj_basico AS BIGINT)               AS cnpj_basico,
                CAST(cnpj_basico AS BIGINT) * 1000000
                  + CAST(cnpj_ordem AS BIGINT) * 100
                  + CAST(cnpj_dv    AS BIGINT)            AS CNPJ,
                municipio,
                tipo_de_logradouro,
                logradouro,
                bairro,
                numero,
                situacao_cadastral,
                data_situacao_cadastral,
                cnae_fiscal_principal,
                cnae_fiscal_secundaria
            FROM '{estab_path}'
            WHERE uf = 'MG'
        """)

        # 2) Razão social só das empresas que têm estabelecimento em MG,
        #    1 linha por cnpj_basico para o join nunca duplicar estabelecimentos.
        con.execute(f"""
            CREATE TEMP TABLE emp_mg AS
            SELECT TRY_CAST(cnpj_basico AS BIGINT) AS cnpj_basico,
                   ANY_VALUE(razao_social)         AS razao_social
            FROM '{empresas_path}'
            WHERE TRY_CAST(cnpj_basico AS BIGINT) IN (SELECT cnpj_basico FROM estab_mg)
            GROUP BY 1
        """)

        con.execute("""
            CREATE TEMP TABLE mg_base AS
            SELECT
                e.CNPJ,
                e.municipio,
                e.tipo_de_logradouro,
                e.logradouro,
                e.bairro,
                e.numero,
                e.situacao_cadastral,
                e.data_situacao_cadastral,
                e.cnae_fiscal_principal,
                e.cnae_fiscal_secundaria,
                emp.razao_social
            FROM estab_mg e
            LEFT JOIN emp_mg emp USING (cnpj_basico)
            ORDER BY e.CNPJ
        """)
        con.execute("DROP TABLE estab_mg")
        con.execute("DROP TABLE emp_mg")

        total = con.execute("SELECT COUNT(*) FROM mg_base").fetchone()[0]
        if total == 0:
            raise RuntimeError("Nenhum estabelecimento de MG encontrado em estabelecimentos.parquet")

        tamanho_parte = -(-total // num_parts)  # ceil division

        row_counts = []
        for i in range(num_parts):
            tmp_path = os.path.join(output_dir, f'estabelecimentos_mg_part{i + 1}.parquet.tmp')
            tmp_paths.append(tmp_path)
            offset = i * tamanho_parte
            con.execute(f"""
                COPY (SELECT * FROM mg_base OFFSET {offset} LIMIT {tamanho_parte})
                TO '{tmp_path}' (FORMAT PARQUET, COMPRESSION ZSTD, COMPRESSION_LEVEL {COMPRESSION_LEVEL})
            """)
            row_counts.append(con.execute(f"SELECT COUNT(*) FROM read_parquet('{tmp_path}')").fetchone()[0])
    except BaseException:
        con.close()
        for p in tmp_paths:
            if os.path.exists(p):
                os.remove(p)
        raise
    con.close()

    if sum(row_counts) != total:
        raise RuntimeError(f"Contagem divergente: {sum(row_counts)} gravadas vs {total} esperadas")

    # Só agora remove as partes antigas (inclusive de execuções com um num_parts
    # diferente, que o glob 'part*.parquet' dos apps capturaria junto) e
    # coloca as novas no lugar.
    for f in glob.glob(os.path.join(output_dir, 'estabelecimentos_mg_part*.parquet')):
        os.remove(f)
    output_paths = []
    for tmp_path in tmp_paths:
        final_path = tmp_path[:-len('.tmp')]
        os.replace(tmp_path, final_path)
        output_paths.append(final_path)

    elapsed = time.time() - start
    sizes_mb = [os.path.getsize(p) / (1024 * 1024) for p in output_paths]

    print(f"Concluído em {elapsed / 60:.1f} min")
    print(f"  Total : {total:,} linhas em {num_parts} partes")
    for i, (rows, size_mb) in enumerate(zip(row_counts, sizes_mb), start=1):
        print(f"  Part{i} : {rows:,} linhas ({size_mb:.1f} MB)")

    grandes = [p for p, s in zip(output_paths, sizes_mb) if s > MAX_SIZE_MB]
    if grandes:
        print(f"\nAviso: {len(grandes)} parte(s) acima de {MAX_SIZE_MB}MB. "
              f"Aumente num_parts na próxima execução.")

    return {
        'total': total,
        'num_parts': num_parts,
        'row_counts': row_counts,
        'sizes_mb': sizes_mb,
        'elapsed_s': elapsed,
    }


if __name__ == '__main__':
    gerar_estabelecimentos_mg()
