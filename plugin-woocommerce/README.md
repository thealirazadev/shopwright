# Shopwright for WooCommerce

WordPress plugin that connects a WooCommerce store to the Shopwright API. One file:
[`shopwright/shopwright.php`](shopwright/shopwright.php).

## What it does

- **Connect.** WooCommerce > Shopwright has a Connect button. It sends the owner to
  WooCommerce's own key-request screen; on approval WooCommerce gives the API a read/write REST
  key directly, so nobody copies keys. The API sets up product webhooks and syncs the catalog.
- **Widget.** Once connected, the storefront footer loads the widget script with this store's id.
- **Policies.** WooCommerce has no REST endpoint for store policies, so the plugin serves
  `GET /wp-json/shopwright/v1/policies` behind the same key: the refund and returns page, terms,
  and privacy page from WooCommerce and WordPress settings, and a shipping page chosen here.
- **Disconnect.** Deletes the Shopwright REST key and webhooks, so access ends at once.
  Uninstalling does the same and removes the plugin's options.

## Requirements

WordPress 6.5+, WooCommerce, PHP 8.1+, pretty permalinks, and HTTPS: WooCommerce only accepts a
REST key over a secure connection. The API needs `WOOCOMMERCE_CONNECT_SECRET` set and an HTTPS
`APP_URL`.

## Install

Zip the `shopwright/` folder and upload it under Plugins > Add New, or copy it into
`wp-content/plugins/`. Then fill in the API address and widget script URL and press Connect.

## Limits

- Cancelling a paid order also needs a refund, which WooCommerce does not do on cancel, so the
  merchant does both in WooCommerce. Shopwright cancels only unpaid orders.
- The return link after connecting assumes WordPress's admin lives under the site address.
- Not yet tried against a live store; the API side is covered by tests with mocked responses.
