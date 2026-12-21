Shader "Hidden/YousaStage/PostFx"
{
    Properties
    {
        _MainTex ("Texture", 2D) = "white" {}
        _BloomTex ("Bloom Texture", 2D) = "black" {}
        _DiffusionTex ("Diffusion Texture", 2D) = "black" {}
        _Brightness ("Brightness", Float) = 0.96
        _BloomIntensity ("Bloom Intensity", Float) = 0.0
        _BloomThreshold ("Bloom Threshold", Float) = 0.72
        _BloomKnee ("Bloom Knee", Float) = 0.30
        _DiffusionIntensity ("Diffusion Intensity", Float) = 0.0
        _DiffusionThreshold ("Diffusion Threshold", Float) = 0.48
        _DiffusionKnee ("Diffusion Knee", Float) = 0.35
        _ToneShoulder ("Tone Shoulder", Float) = 0.0
        _WarmTint ("Warm Tint", Color) = (1, 1, 1, 1)
        _SilhouetteWidth ("Silhouette Width", Float) = 0.0
        _SilhouetteStrength ("Silhouette Strength", Float) = 0.0
        _SilhouetteTint ("Silhouette Tint", Color) = (0.54, 0.43, 0.56, 1.0)
        _BlurDir ("Blur Direction", Vector) = (1, 0, 0, 0)
    }
    SubShader
    {
        Cull Off ZWrite Off ZTest Always

        CGINCLUDE
        #include "UnityCG.cginc"

        struct appdata
        {
            float4 vertex : POSITION;
            float2 uv : TEXCOORD0;
        };

        struct v2f
        {
            float2 uv : TEXCOORD0;
            float4 vertex : SV_POSITION;
        };

        sampler2D _MainTex;
        float4 _MainTex_ST;
        float4 _MainTex_TexelSize;
        sampler2D _BloomTex;
        sampler2D _DiffusionTex;
        float _Brightness;
        float _BloomIntensity;
        float _BloomThreshold;
        float _BloomKnee;
        float _DiffusionIntensity;
        float _DiffusionThreshold;
        float _DiffusionKnee;
        float _ToneShoulder;
        float4 _WarmTint;
        float _SilhouetteWidth;
        float _SilhouetteStrength;
        float4 _SilhouetteTint;
        float4 _BlurDir;

        v2f vert(appdata v)
        {
            v2f o;
            o.vertex = UnityObjectToClipPos(v.vertex);
            o.uv = TRANSFORM_TEX(v.uv, _MainTex);
            return o;
        }

        float4 BrightPass4Tap(float2 uv, float threshold, float kneeVal)
        {
            float2 off = _MainTex_TexelSize.xy * 0.5;
            float4 s0 = tex2D(_MainTex, uv + float2(-off.x, -off.y));
            float4 s1 = tex2D(_MainTex, uv + float2( off.x, -off.y));
            float4 s2 = tex2D(_MainTex, uv + float2(-off.x,  off.y));
            float4 s3 = tex2D(_MainTex, uv + float2( off.x,  off.y));

            float w0 = saturate(s0.a);
            float w1 = saturate(s1.a);
            float w2 = saturate(s2.a);
            float w3 = saturate(s3.a);
            float3 hdr = (s0.rgb * w0 + s1.rgb * w1 + s2.rgb * w2 + s3.rgb * w3) * 0.25;

            float luma = max(hdr.r, max(hdr.g, hdr.b));
            float knee = max(kneeVal, 1e-4);
            float soft = clamp(luma - (threshold - knee), 0.0, 2.0 * knee);
            soft = (soft * soft) / (4.0 * knee);
            float contrib = max(soft, luma - threshold) / max(luma, 1e-4);
            return float4(max(hdr * contrib, 0.0), 1.0);
        }
        ENDCG

        // Pass 0: UnpremultiplyHdr (Linear HDR space, preserves values > 1.0)
        Pass
        {
            CGPROGRAM
            #pragma vertex vert
            #pragma fragment fragPass0

            float4 fragPass0(v2f i) : SV_Target
            {
                float4 col = tex2D(_MainTex, i.uv);
                if (col.a <= 1e-4)
                {
                    return float4(0.0, 0.0, 0.0, 0.0);
                }
                float3 straight = max(col.rgb / col.a, 0.0);
                return float4(straight, saturate(col.a));
            }
            ENDCG
        }

        // Pass 1: BrightPassDownsample (4-tap alpha-weighted downsample + soft-knee threshold)
        Pass
        {
            CGPROGRAM
            #pragma vertex vert
            #pragma fragment fragPass1

            float4 fragPass1(v2f i) : SV_Target
            {
                return BrightPass4Tap(i.uv, _BloomThreshold, _BloomKnee);
            }
            ENDCG
        }

        // Pass 2: SeparableBlur (9-tap separable Gaussian blur along _BlurDir)
        Pass
        {
            CGPROGRAM
            #pragma vertex vert
            #pragma fragment fragPass2

            float4 fragPass2(v2f i) : SV_Target
            {
                static const float weights[5] = { 0.22702703, 0.19459459, 0.12162162, 0.05405405, 0.01621622 };
                float2 stepUv = _BlurDir.xy;
                float3 accum = tex2D(_MainTex, i.uv).rgb * weights[0];
                [unroll]
                for (int k = 1; k <= 4; k++)
                {
                    float2 d = stepUv * (float)k;
                    accum += tex2D(_MainTex, i.uv + d).rgb * weights[k];
                    accum += tex2D(_MainTex, i.uv - d).rgb * weights[k];
                }
                return float4(max(accum, 0.0), 1.0);
            }
            ENDCG
        }

        // Pass 3: CompositeFinal (alpha-safe inner bloom + 1/8 creamy diffusion + brightness + soft shoulder roll-off)
        Pass
        {
            CGPROGRAM
            #pragma vertex vert
            #pragma fragment fragPass3

            float4 fragPass3(v2f i) : SV_Target
            {
                float4 baseCol = tex2D(_MainTex, i.uv);
                if (baseCol.a <= 1e-4)
                {
                    return float4(0.0, 0.0, 0.0, 0.0);
                }

                float innerMask = smoothstep(0.05, 0.5, baseCol.a);
                float3 bloom = tex2D(_BloomTex, i.uv).rgb;
                float3 diffusion = tex2D(_DiffusionTex, i.uv).rgb * float3(1.04, 0.98, 0.955);
                float3 rgb = baseCol.rgb
                           + bloom * _BloomIntensity * innerMask
                           + diffusion * _DiffusionIntensity * innerMask;
                rgb *= _Brightness;
                rgb *= _WarmTint.rgb;

                if (_ToneShoulder > 0.001)
                {
                    float shoulder = 0.82;
                    float peak = max(rgb.r, max(rgb.g, rgb.b));
                    if (peak > shoulder)
                    {
                        float over = peak - shoulder;
                        float rolledPeak = shoulder + (1.0 - shoulder) * (over / (over + (1.0 - shoulder) * 1.15));
                        float scale = lerp(1.0, rolledPeak / max(peak, 1e-4), saturate(_ToneShoulder));
                        rgb *= scale;
                    }
                }

                if (_SilhouetteWidth > 0.05 && _SilhouetteStrength > 0.001)
                {
                    float2 r0 = _MainTex_TexelSize.xy * (_SilhouetteWidth * 0.52);
                    float minA0 = min(
                        min(tex2D(_MainTex, i.uv + float2(r0.x, 0.0)).a, tex2D(_MainTex, i.uv - float2(r0.x, 0.0)).a),
                        min(tex2D(_MainTex, i.uv + float2(0.0, r0.y)).a, tex2D(_MainTex, i.uv - float2(0.0, r0.y)).a)
                    );

                    float2 d1 = _MainTex_TexelSize.xy * (_SilhouetteWidth * 0.76);
                    float minA1 = min(
                        min(tex2D(_MainTex, i.uv + float2(d1.x, d1.y)).a, tex2D(_MainTex, i.uv + float2(-d1.x, d1.y)).a),
                        min(tex2D(_MainTex, i.uv + float2(d1.x, -d1.y)).a, tex2D(_MainTex, i.uv + float2(-d1.x, -d1.y)).a)
                    );

                    float edgeOuter = saturate(1.0 - minA0);
                    float edgeInner = saturate(1.0 - minA1);
                    float edgeMask = saturate(edgeOuter * 0.72 + edgeInner * 0.48);
                    float opaqueWeight = smoothstep(0.30, 0.85, baseCol.a);
                    float contourAmt = smoothstep(0.08, 0.92, edgeMask) * opaqueWeight * saturate(_SilhouetteStrength);
                    float3 contourRgb = max(rgb * _SilhouetteTint.rgb, float3(0.012, 0.008, 0.012));
                    rgb = lerp(rgb, contourRgb, contourAmt);
                }

                return float4(saturate(rgb), saturate(baseCol.a));
            }
            ENDCG
        }

        // Pass 4: DiffusionBrightPass (low-threshold soft-knee downsample for Pro-Mist creamy veil)
        Pass
        {
            CGPROGRAM
            #pragma vertex vert
            #pragma fragment fragPass4

            float4 fragPass4(v2f i) : SV_Target
            {
                return BrightPass4Tap(i.uv, _DiffusionThreshold, _DiffusionKnee);
            }
            ENDCG
        }
    }
}
