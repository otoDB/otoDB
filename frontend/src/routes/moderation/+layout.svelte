<script lang="ts">
	import { m } from '$lib/paraglide/messages.js';
	import Section from '$lib/Section.svelte';

	let { data, children } = $props();
</script>

<Section title={m.minor_inner_lynx_adapt()} menuLinks={data.links}>
	{@render children()}
</Section>
