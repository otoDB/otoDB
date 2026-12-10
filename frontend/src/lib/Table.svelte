<script lang="ts">
	import type { Snippet } from 'svelte';
	import type { HTMLTableAttributes } from 'svelte/elements';

	interface Props extends HTMLTableAttributes {
		children: Snippet;
	}

	let { children, ...rest }: Props = $props();
</script>

<div class="@container isolate w-full overflow-x-auto">
	<table {...rest}>
		{@render children()}
	</table>
</div>

<style>
	table {
		border-collapse: separate;
		border-spacing: 0;
		border-top: 1px solid var(--otodb-color-bg-faint);
		border-left: 1px solid var(--otodb-color-bg-faint);
	}

	table :global {
		th,
		td {
			border-width: 0 1px 1px 0;
		}

		/* Sticky first column */
		tr > :first-child {
			position: sticky;
			left: 0;
			z-index: 1;
			/* At most half the visible width, so other columns can still be seen */
			max-width: 50cqi;
			overflow-wrap: break-word;
		}

		thead tr > :first-child {
			background-color: var(--otodb-color-bg-primary);
		}

		tbody tr > :first-child {
			background-color: color-mix(
				in srgb,
				var(--otodb-color-bg-faint) 75%,
				var(--otodb-color-bg-primary)
			);
			background-image: linear-gradient(var(--otodb-row-bg), var(--otodb-row-bg));
		}
	}
</style>
