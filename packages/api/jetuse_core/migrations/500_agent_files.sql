-- AGC-01 チャット添付の台帳(specs/21 §1)。ファイル本体は Object Storage に置き、
-- ここには位置(object_name)と、添付時に読んだ要約(meta: 尺・行数・列・シート等)を持つ。
--
-- origin='user' は利用者が添付したもの、'tool' はツールが作った中間ファイル
-- (文字起こし全文など)。parent_id は 'tool' の元になったファイル。
-- expires_at を過ぎた行と実体は agent_files.purge_expired が消す(既定 7 日)。
-- 時刻は UTC で入れる(022_video_assets と同じ流儀)。
CREATE TABLE agent_files (
  id VARCHAR2(36) PRIMARY KEY,
  owner_sub VARCHAR2(255) NOT NULL,
  filename VARCHAR2(400 CHAR) NOT NULL,
  media_type VARCHAR2(255) NOT NULL,
  bytes NUMBER NOT NULL,
  object_name VARCHAR2(1024) NOT NULL,
  origin VARCHAR2(16) DEFAULT 'user' NOT NULL,
  parent_id VARCHAR2(36),
  meta CLOB DEFAULT '{}' NOT NULL,
  created_at TIMESTAMP DEFAULT SYS_EXTRACT_UTC(SYSTIMESTAMP) NOT NULL,
  expires_at TIMESTAMP NOT NULL,
  CONSTRAINT agent_files_origin_ck CHECK (origin IN ('user', 'tool')),
  CONSTRAINT agent_files_meta_json CHECK (meta IS JSON)
);

-- 所有者ごとの一覧・期限切れの掃除。
CREATE INDEX agent_files_owner_idx ON agent_files(owner_sub, created_at);
CREATE INDEX agent_files_expires_idx ON agent_files(expires_at)
