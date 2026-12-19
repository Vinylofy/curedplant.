create schema if not exists retention_private;
revoke all on schema retention_private from public, anon, authenticated;
create table retention_private.bol_state (
  shop_id text not null,
  source_product_id text not null,
  ean text not null,
  content_hash bytea not null check(octet_length(content_hash)=32),
  primary key (shop_id, source_product_id)
);
revoke all on retention_private.bol_state from public, anon, authenticated;
alter table retention_private.bol_state enable row level security;
