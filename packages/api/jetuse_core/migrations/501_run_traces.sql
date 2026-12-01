-- AGC-02 実行トレース(specs/21 §5)。エージェント 1 ターン(run_id)のツール 1 回につき 1 行。
-- step=0 はオーケストレーター LLM(tool='llm')。構成図と製品カードはこの行から決定的に作る。
-- product_ids / input_file_ids / output_file_ids は JSON 配列。
CREATE TABLE run_traces (
  run_id VARCHAR2(36) NOT NULL,
  step NUMBER NOT NULL,
  owner_sub VARCHAR2(255) NOT NULL,
  conversation_id VARCHAR2(36),
  tool VARCHAR2(100) NOT NULL,
  product_ids VARCHAR2(1000) DEFAULT '[]' NOT NULL,
  input_file_ids VARCHAR2(2000) DEFAULT '[]' NOT NULL,
  output_file_ids VARCHAR2(2000) DEFAULT '[]' NOT NULL,
  duration_ms NUMBER,
  status VARCHAR2(16) NOT NULL,
  summary VARCHAR2(1000 CHAR),
  created_at TIMESTAMP DEFAULT SYS_EXTRACT_UTC(SYSTIMESTAMP) NOT NULL,
  CONSTRAINT run_traces_pk PRIMARY KEY (run_id, step),
  CONSTRAINT run_traces_products_json CHECK (product_ids IS JSON),
  CONSTRAINT run_traces_inputs_json CHECK (input_file_ids IS JSON),
  CONSTRAINT run_traces_outputs_json CHECK (output_file_ids IS JSON)
);

CREATE INDEX run_traces_owner_idx ON run_traces(owner_sub, created_at)
