using System.Collections.Generic;

namespace YousaStage.Net
{
    // All operations run under the server session gate, including dispatch.
    // Move a replacement to its actual arrival position, never ahead of a control.
    internal sealed class StageCommandQueue<T>
    {
        private sealed class Entry
        {
            public long Order;
            public float BlinkPeak;
            public string Slot;
            public T Command;
            public int Bytes;
        }

        internal const int Capacity = 128;
        internal const int FrameBudget = 12;
        private const int ByteBudget = 8 * 1024 * 1024;
        private readonly Queue<Entry> _controls = new Queue<Entry>();
        private readonly Dictionary<string, Entry> _latest = new Dictionary<string, Entry>();
        private long _order;
        private long _generation;
        private int _bytes;

        public void Reset(long generation)
        {
            _generation = generation;
            _controls.Clear();
            _order = 0;
            _latest.Clear();
            _bytes = 0;
        }

        public bool TryEnqueue(long generation, string type, T command, int bytes, float blink = 0f)
        {
            if (generation == 0 || generation != _generation) return false;
            string slot = null;
            switch (type)
            {
                case "pose": case "set_pose": case "pose_frame": slot = "pose"; break;
                case "viewport": case "set_viewport": slot = "viewport"; break;
                case "pointer_3d": slot = type; break;
            }
            if (slot == null && (_controls.Count >= Capacity || bytes > ByteBudget - _bytes))
                return false;

            var entry = new Entry { Order = ++_order, Slot = slot, Command = command, Bytes = bytes };
            if (slot != null)
            {
                // Each of the three slots is bounded by the WebSocket message limit.
                Entry prior;
                if (slot == "pose")
                    entry.BlinkPeak = _latest.TryGetValue(slot, out prior)
                        ? System.Math.Max(prior.BlinkPeak, blink) : blink;
                _latest[slot] = entry;
            }
            else
            {
                _controls.Enqueue(entry);
                _bytes += bytes;
            }
            return true;
        }

        public bool TryDequeue(long generation, out T command, out float blinkPeak)
        {
            command = default(T);
            blinkPeak = 0f;
            if (generation != _generation) return false;
            Entry next = _controls.Count == 0 ? null : _controls.Peek();
            foreach (Entry frame in _latest.Values)
                if (next == null || frame.Order < next.Order) next = frame;
            if (next == null) return false;
            if (next.Slot != null) _latest.Remove(next.Slot);
            else
            {
                _controls.Dequeue();
                _bytes -= next.Bytes;
            }
            command = next.Command;
            blinkPeak = next.BlinkPeak;
            return true;
        }
    }
}
