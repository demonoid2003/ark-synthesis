-- Test schema. No payment or delivery operations are enabled.
CREATE TABLE IF NOT EXISTS shop_users (
    steam_id text PRIMARY KEY CHECK (steam_id ~ '^[0-9]{17}$'),
    created_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS game_servers (
    server_id text PRIMARY KEY,
    display_name text NOT NULL,
    enabled boolean NOT NULL DEFAULT false
);

CREATE TABLE IF NOT EXISTS shop_orders (
    order_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    steam_id text NOT NULL REFERENCES shop_users(steam_id),
    server_id text REFERENCES game_servers(server_id),
    total_kopecks bigint NOT NULL CHECK (total_kopecks >= 0),
    currency text NOT NULL DEFAULT 'RUB' CHECK (currency = 'RUB'),
    is_test boolean NOT NULL DEFAULT true CHECK (is_test),
    payment_status text NOT NULL DEFAULT 'draft'
        CHECK (payment_status IN ('draft','pending','paid','failed','cancelled','refunded')),
    delivery_status text NOT NULL DEFAULT 'not_started'
        CHECK (delivery_status IN ('not_started','queued','processing','delivered','failed','review')),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS shop_orders_owner_created_idx ON shop_orders (steam_id, created_at DESC, order_id DESC);

CREATE TABLE IF NOT EXISTS shop_order_items (
    order_id bigint NOT NULL REFERENCES shop_orders(order_id),
    product_id text NOT NULL,
    product_name text NOT NULL,
    quantity integer NOT NULL CHECK (quantity > 0),
    unit_price_kopecks bigint NOT NULL CHECK (unit_price_kopecks >= 0),
    PRIMARY KEY (order_id, product_id)
);

-- Only Server21 is owned by this shop. Enabled means selectable for test orders only.
INSERT INTO game_servers (server_id, display_name, enabled)
VALUES ('omega_server21', 'NEW Ark Synthesis Omega Pve x10 OMEGA', true)
ON CONFLICT (server_id) DO UPDATE SET display_name = EXCLUDED.display_name, enabled = true;

ALTER TABLE shop_orders ADD COLUMN IF NOT EXISTS checkout_key text;
CREATE UNIQUE INDEX IF NOT EXISTS shop_orders_checkout_key_idx ON shop_orders (checkout_key);

-- Isolated one-shot connection probe, not fulfillment of purchased products.
CREATE TABLE IF NOT EXISTS rcon_test_jobs (
    order_id bigint PRIMARY KEY REFERENCES shop_orders(order_id),
    steam_id text NOT NULL REFERENCES shop_users(steam_id),
    state text NOT NULL DEFAULT 'queued' CHECK (state IN ('queued','claimed','review','verified')),
    created_at timestamptz NOT NULL DEFAULT now(),
    claimed_at timestamptz,
    finished_at timestamptz,
    result text CHECK (result IN ('reply','uncertain'))
);
