<?php
/**
 * Plugin Name:       Shopwright
 * Description:       Connects this store to Shopwright, the support assistant that answers shoppers from your catalog and policies.
 * Version:           0.1.0
 * Requires at least: 6.5
 * Requires PHP:      8.1
 * Requires Plugins:  woocommerce
 * License:           MIT
 * Text Domain:       shopwright
 */

defined( 'ABSPATH' ) || exit;

const SHOPWRIGHT_OPTIONS = array( 'shopwright_api_url', 'shopwright_widget_url', 'shopwright_shipping_page', 'shopwright_connected' );

/**
 * The id Shopwright knows this store by: the host and path of the site address.
 */
function shopwright_store_id(): string {
	$parts = wp_parse_url( home_url( '/' ) );
	return strtolower( $parts['host'] ?? '' ) . rtrim( $parts['path'] ?? '', '/' );
}

function shopwright_api_url(): string {
	return untrailingslashit( (string) get_option( 'shopwright_api_url', '' ) );
}

/*
 * Store policies. WooCommerce has no REST endpoint for them, so the Shopwright API reads them
 * here with the same REST key it uses for products and orders.
 */

add_filter(
	'woocommerce_rest_is_request_to_rest_api',
	static function ( bool $is_rest_api_request ): bool {
		// Lets WooCommerce authenticate its REST key on this plugin's routes too.
		$uri = wp_unslash( $_SERVER['REQUEST_URI'] ?? '' ); // phpcs:ignore WordPress.Security.ValidatedSanitizedInput
		return $is_rest_api_request || str_contains( $uri, trailingslashit( rest_get_url_prefix() ) . 'shopwright/' );
	}
);

add_action(
	'rest_api_init',
	static function (): void {
		register_rest_route(
			'shopwright/v1',
			'/policies',
			array(
				'methods'             => 'GET',
				'callback'            => 'shopwright_policies',
				'permission_callback' => static fn() => current_user_can( 'manage_woocommerce' ),
			)
		);
	}
);

function shopwright_policies(): array {
	$pages = array(
		'REFUND_POLICY'    => (int) get_option( 'woocommerce_refund_returns_page_id' ),
		'TERMS_OF_SERVICE' => wc_terms_and_conditions_page_id(),
		'PRIVACY_POLICY'   => (int) get_option( 'wp_page_for_privacy_policy' ),
		'SHIPPING_POLICY'  => (int) get_option( 'shopwright_shipping_page' ),
	);
	$policies = array();
	foreach ( $pages as $kind => $page_id ) {
		$page = $page_id ? get_post( $page_id ) : null;
		if ( ! $page || 'publish' !== $page->post_status || '' !== $page->post_password ) {
			continue;
		}
		$policies[] = array(
			'kind'      => $kind,
			'title'     => get_the_title( $page ),
			'body_html' => apply_filters( 'the_content', $page->post_content ),
			'url'       => get_permalink( $page ),
		);
	}
	return $policies;
}

/*
 * Storefront widget.
 */

add_action(
	'wp_footer',
	static function (): void {
		$widget = (string) get_option( 'shopwright_widget_url', '' );
		if ( ! $widget || ! shopwright_api_url() || ! get_option( 'shopwright_connected' ) ) {
			return;
		}
		wp_print_script_tag(
			array(
				'src'       => esc_url( $widget ),
				'data-api'  => shopwright_api_url(),
				'data-shop' => shopwright_store_id(),
				'defer'     => true,
			)
		);
	}
);

/*
 * Settings page: WooCommerce > Shopwright. Connecting asks WooCommerce for a read/write REST
 * key on this screen; WooCommerce sends it to the Shopwright API and returns here.
 */

add_action(
	'admin_init',
	static function (): void {
		register_setting( 'shopwright', 'shopwright_api_url', array( 'sanitize_callback' => 'esc_url_raw' ) );
		register_setting( 'shopwright', 'shopwright_widget_url', array( 'sanitize_callback' => 'esc_url_raw' ) );
		register_setting( 'shopwright', 'shopwright_shipping_page', array( 'sanitize_callback' => 'absint' ) );
	}
);

add_action(
	'admin_menu',
	static function (): void {
		add_submenu_page( 'woocommerce', 'Shopwright', 'Shopwright', 'manage_woocommerce', 'shopwright', 'shopwright_settings_page' );
	}
);

function shopwright_settings_page(): void {
	// WooCommerce returns here with success=1 or 0 once the owner answers the key request.
	$answer = isset( $_GET['success'] ) ? sanitize_key( wp_unslash( $_GET['success'] ) ) : null; // phpcs:ignore WordPress.Security.NonceVerification
	if ( '1' === $answer ) {
		update_option( 'shopwright_connected', time() );
	}
	$api     = shopwright_api_url();
	$secure  = str_starts_with( home_url( '/' ), 'https://' );
	$connect = add_query_arg( 'store', rawurlencode( home_url( '/' ) ), $api . '/connect/woocommerce/install' );
	?>
	<div class="wrap">
		<h1>Shopwright</h1>
		<?php if ( '1' === $answer ) : ?>
			<div class="notice notice-success"><p>Connected. Shopwright is reading your catalog; answers start once it finishes.</p></div>
		<?php elseif ( '0' === $answer ) : ?>
			<div class="notice notice-warning"><p>The connection was declined, so Shopwright has no access.</p></div>
		<?php endif; ?>

		<form method="post" action="options.php">
			<?php settings_fields( 'shopwright' ); ?>
			<table class="form-table" role="presentation">
				<tr>
					<th scope="row"><label for="shopwright_api_url">API address</label></th>
					<td><input type="url" class="regular-text" id="shopwright_api_url" name="shopwright_api_url" value="<?php echo esc_attr( $api ); ?>" placeholder="https://api.example.com"></td>
				</tr>
				<tr>
					<th scope="row"><label for="shopwright_widget_url">Widget script</label></th>
					<td><input type="url" class="regular-text" id="shopwright_widget_url" name="shopwright_widget_url" value="<?php echo esc_attr( (string) get_option( 'shopwright_widget_url', '' ) ); ?>" placeholder="https://cdn.example.com/widget.js"></td>
				</tr>
				<tr>
					<th scope="row"><label for="shopwright_shipping_page">Shipping policy page</label></th>
					<td>
						<?php
						wp_dropdown_pages(
							array(
								'name'              => 'shopwright_shipping_page',
								'id'                => 'shopwright_shipping_page',
								'selected'          => (int) get_option( 'shopwright_shipping_page' ),
								'show_option_none'  => '(none)',
								'option_none_value' => '0',
							)
						);
						?>
						<p class="description">Refund, terms, and privacy pages come from your WooCommerce and privacy settings.</p>
					</td>
				</tr>
			</table>
			<?php submit_button(); ?>
		</form>

		<h2>Connection</h2>
		<?php if ( ! $secure ) : ?>
			<p>Your site must use HTTPS: WooCommerce only accepts REST keys over a secure connection.</p>
		<?php elseif ( ! $api ) : ?>
			<p>Save the API address first.</p>
		<?php else : ?>
			<p>
				<a class="button button-primary" href="<?php echo esc_url( $connect ); ?>"><?php echo get_option( 'shopwright_connected' ) ? 'Reconnect' : 'Connect'; ?></a>
				<?php if ( get_option( 'shopwright_connected' ) ) : ?>
					<a class="button" href="<?php echo esc_url( wp_nonce_url( admin_url( 'admin-post.php?action=shopwright_disconnect' ), 'shopwright_disconnect' ) ); ?>">Disconnect</a>
				<?php endif; ?>
			</p>
		<?php endif; ?>
	</div>
	<?php
}

/*
 * Disconnecting revokes the key and removes the webhooks, so Shopwright loses access at once.
 */

function shopwright_disconnect(): void {
	global $wpdb;
	if ( class_exists( 'WC_Data_Store' ) ) {
		foreach ( WC_Data_Store::load( 'webhook' )->get_webhooks_ids() as $id ) {
			$webhook = wc_get_webhook( $id );
			if ( $webhook && str_starts_with( $webhook->get_name(), 'Shopwright ' ) ) {
				$webhook->delete( true );
			}
		}
	}
	// wc-auth names the key "<app name> - API (<date>)".
	$wpdb->query( $wpdb->prepare( "DELETE FROM {$wpdb->prefix}woocommerce_api_keys WHERE description LIKE %s", 'Shopwright - API (%' ) ); // phpcs:ignore WordPress.DB.DirectDatabaseQuery
	delete_option( 'shopwright_connected' );
}

add_action(
	'admin_post_shopwright_disconnect',
	static function (): void {
		check_admin_referer( 'shopwright_disconnect' );
		if ( ! current_user_can( 'manage_woocommerce' ) ) {
			wp_die( 'You are not allowed to disconnect Shopwright.', 403 );
		}
		shopwright_disconnect();
		wp_safe_redirect( admin_url( 'admin.php?page=shopwright' ) );
		exit;
	}
);

register_uninstall_hook( __FILE__, 'shopwright_uninstall' );

function shopwright_uninstall(): void {
	shopwright_disconnect();
	foreach ( SHOPWRIGHT_OPTIONS as $option ) {
		delete_option( $option );
	}
}
