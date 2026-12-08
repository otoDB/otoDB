// Display "sensitive" tweets in embeds (requires being logged in)

(function() {
	'use strict';

	async function fetchTweetAsUser(tweetId) {
		const variables = { tweetIds: [tweetId], includePromotedContent: false, withVoice: false, withCommunity: false };
		const response = await fetch(
			'https://x.com/i/api/graphql/yW_CmYWEKwaOpAEHpNSReg/TweetResultsByRestIds?' +
				new URLSearchParams({ variables: JSON.stringify(variables) })
		);
		const result = response.ok ? (await response.json()).data?.tweetResult?.[0]?.result : null;
		// "Sensitive" tweets are wrapped in TweetWithVisibilityResults
		const tweet = result?.tweet ?? result;
		return tweet?.legacy ? toSyndicationTweet(tweet) : null;
	}

	function toSyndicationTweet({ legacy, core }) {
		const user = core.user_results.result;
		const media = legacy.extended_entities?.media ?? [];
		const video = media.find(m => m.video_info);
		return {
			...legacy,
			__typename: 'Tweet',
			text: legacy.full_text,
			conversation_count: legacy.reply_count,
			user: {
				name: user.core.name,
				screen_name: user.core.screen_name,
				profile_image_url_https: user.avatar.image_url
			},
			mediaDetails: media,
			photos: media.filter(m => m.type === 'photo').map(m => ({
				url: m.media_url_https,
				width: m.original_info.width,
				height: m.original_info.height,
				expandedUrl: m.expanded_url
			})),
			video: video && {
				aspectRatio: video.video_info.aspect_ratio,
				poster: video.media_url_https,
				variants: video.video_info.variants.map(v => ({ type: v.content_type, src: v.url }))
			}
		};
	}

	const tweetId = new URLSearchParams(window.location.search).get('id');
	const originalSend = XMLHttpRequest.prototype.send;

	XMLHttpRequest.prototype.send = function(...args) {
		const pageHandler = this.onreadystatechange;
		if (pageHandler) {
			this.onreadystatechange = async function(event) {
				if (
					this.readyState === 4 &&
					this.responseURL.startsWith('https://cdn.syndication.twimg.com/tweet-result') &&
					this.responseText.includes('"TweetTombstone"')
				) {
					try {
						const tweet = await fetchTweetAsUser(tweetId);
						if (tweet) {
							Object.defineProperty(this, 'responseText', { value: JSON.stringify(tweet) });
						}
					} catch (e) {
						console.error('Error fetching tweet as user:', e);
					}
				}
				return pageHandler.call(this, event);
			};
		}
		return originalSend.apply(this, args);
	};
})();
