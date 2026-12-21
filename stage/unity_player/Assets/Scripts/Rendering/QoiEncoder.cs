using System;

namespace YousaStage.Rendering
{
    /// <summary>
    /// Allocation-free QOI v1.0 RGBA (channels=4, colorspace=0) encoder matching frontend qoiDecoder.ts.
    /// </summary>
    public sealed class QoiEncoder
    {
        private const int HeaderBytes = 14;
        private const int EndMarkerBytes = 8;

        private readonly uint[] _index = new uint[64];

        /// <summary>
        /// Encodes RGBA8 pixel data into QOI v1.0 format, returning the encoded byte length in outBuffer.
        /// </summary>
        public int EncodeRgba(byte[] rgba, int width, int height, bool flipVertical, ref byte[] outBuffer)
        {
            if (rgba == null) throw new ArgumentNullException(nameof(rgba));
            if (width <= 0 || height <= 0) throw new ArgumentOutOfRangeException(nameof(width));
            int expectedBytes = width * height * 4;
            if (rgba.Length < expectedBytes)
            {
                throw new ArgumentException($"Expected at least {expectedBytes} RGBA bytes, got {rgba.Length}.", nameof(rgba));
            }

            int maxLen = HeaderBytes + (width * height * 5) + EndMarkerBytes;
            if (outBuffer == null || outBuffer.Length < maxLen)
            {
                outBuffer = new byte[maxLen];
            }

            Array.Clear(_index, 0, _index.Length);

            int p = 0;
            // Magic "qoif"
            outBuffer[p++] = 0x71;
            outBuffer[p++] = 0x6f;
            outBuffer[p++] = 0x69;
            outBuffer[p++] = 0x66;
            // Big-endian width & height
            outBuffer[p++] = (byte)(width >> 24);
            outBuffer[p++] = (byte)(width >> 16);
            outBuffer[p++] = (byte)(width >> 8);
            outBuffer[p++] = (byte)width;
            outBuffer[p++] = (byte)(height >> 24);
            outBuffer[p++] = (byte)(height >> 16);
            outBuffer[p++] = (byte)(height >> 8);
            outBuffer[p++] = (byte)height;
            // Channels = 4 (RGBA), colorspace = 0 (sRGB with linear alpha)
            outBuffer[p++] = 4;
            outBuffer[p++] = 0;

            byte prevR = 0;
            byte prevG = 0;
            byte prevB = 0;
            byte prevA = 255;
            uint prevPx = 0x000000FFu;
            int run = 0;

            int lastRow = height - 1;
            int lastCol = width - 1;

            for (int row = 0; row < height; row++)
            {
                int srcY = flipVertical ? (lastRow - row) : row;
                int rowBase = srcY * width * 4;
                bool isLastRow = row == lastRow;

                for (int col = 0; col < width; col++)
                {
                    int srcIdx = rowBase + (col * 4);
                    byte r = rgba[srcIdx];
                    byte g = rgba[srcIdx + 1];
                    byte b = rgba[srcIdx + 2];
                    byte a = rgba[srcIdx + 3];
                    uint px = ((uint)r << 24) | ((uint)g << 16) | ((uint)b << 8) | a;

                    if (px == prevPx)
                    {
                        run++;
                        if (run == 62 || (isLastRow && col == lastCol))
                        {
                            outBuffer[p++] = (byte)(0xc0 | (run - 1));
                            run = 0;
                        }
                    }
                    else
                    {
                        if (run > 0)
                        {
                            outBuffer[p++] = (byte)(0xc0 | (run - 1));
                            run = 0;
                        }

                        int indexPos = (r * 3 + g * 5 + b * 7 + a * 11) & 63;
                        if (_index[indexPos] == px)
                        {
                            outBuffer[p++] = (byte)indexPos;
                        }
                        else
                        {
                            _index[indexPos] = px;

                            if (a == prevA)
                            {
                                sbyte vr = (sbyte)(r - prevR);
                                sbyte vg = (sbyte)(g - prevG);
                                sbyte vb = (sbyte)(b - prevB);

                                sbyte vgR = (sbyte)(vr - vg);
                                sbyte vgB = (sbyte)(vb - vg);

                                if (vr > -3 && vr < 2 &&
                                    vg > -3 && vg < 2 &&
                                    vb > -3 && vb < 2)
                                {
                                    outBuffer[p++] = (byte)(0x40 | ((vr + 2) << 4) | ((vg + 2) << 2) | (vb + 2));
                                }
                                else if (vgR > -9 && vgR < 8 &&
                                         vg > -33 && vg < 32 &&
                                         vgB > -9 && vgB < 8)
                                {
                                    outBuffer[p++] = (byte)(0x80 | (vg + 32));
                                    outBuffer[p++] = (byte)(((vgR + 8) << 4) | (vgB + 8));
                                }
                                else
                                {
                                    outBuffer[p++] = 0xfe;
                                    outBuffer[p++] = r;
                                    outBuffer[p++] = g;
                                    outBuffer[p++] = b;
                                }
                            }
                            else
                            {
                                outBuffer[p++] = 0xff;
                                outBuffer[p++] = r;
                                outBuffer[p++] = g;
                                outBuffer[p++] = b;
                                outBuffer[p++] = a;
                            }
                        }

                        prevR = r;
                        prevG = g;
                        prevB = b;
                        prevA = a;
                        prevPx = px;
                    }
                }
            }

            // 8-byte QOI end marker: 00 00 00 00 00 00 00 01
            outBuffer[p++] = 0x00;
            outBuffer[p++] = 0x00;
            outBuffer[p++] = 0x00;
            outBuffer[p++] = 0x00;
            outBuffer[p++] = 0x00;
            outBuffer[p++] = 0x00;
            outBuffer[p++] = 0x00;
            outBuffer[p++] = 0x01;

            return p;
        }
    }
}
