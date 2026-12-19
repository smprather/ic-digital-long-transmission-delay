/// A LEF/DEF orientation. `E` and `W` rotate clockwise and counterclockwise,
/// respectively. The flipped orientations mirror along the axes specified by
/// LEF/DEF (`FN` mirrors the x coordinate and `FS` mirrors the y coordinate).
#[repr(u8)]
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Hash)]
pub enum Orient {
    #[default]
    N,
    S,
    E,
    W,
    FN,
    FS,
    FE,
    FW,
}

impl Orient {
    const ALL: [Self; 8] = [
        Self::N,
        Self::S,
        Self::E,
        Self::W,
        Self::FN,
        Self::FS,
        Self::FE,
        Self::FW,
    ];

    /// Parse a LEF/DEF orientation name, ignoring ASCII case.
    pub fn from_name(name: &str) -> Option<Self> {
        Self::from_bytes(name.as_bytes())
    }

    pub(crate) fn from_bytes(name: &[u8]) -> Option<Self> {
        match name {
            [b'N' | b'n'] => Some(Self::N),
            [b'S' | b's'] => Some(Self::S),
            [b'E' | b'e'] => Some(Self::E),
            [b'W' | b'w'] => Some(Self::W),
            [b'F' | b'f', b'N' | b'n'] => Some(Self::FN),
            [b'F' | b'f', b'S' | b's'] => Some(Self::FS),
            [b'F' | b'f', b'E' | b'e'] => Some(Self::FE),
            [b'F' | b'f', b'W' | b'w'] => Some(Self::FW),
            _ => None,
        }
    }

    /// The uppercase LEF/DEF name.
    pub fn as_str(self) -> &'static str {
        match self {
            Self::N => "N",
            Self::S => "S",
            Self::E => "E",
            Self::W => "W",
            Self::FN => "FN",
            Self::FS => "FS",
            Self::FE => "FE",
            Self::FW => "FW",
        }
    }

    /// Place a LEF point in DEF coordinates. All arguments use the same
    /// units. LEF `ORIGIN` shifts the input point before orientation, and the
    /// oriented `SIZE` boundary anchors at the DEF placement. In raw LEF
    /// geometry coordinates that boundary starts at minus the macro origin.
    /// Returns `None` if the resulting coordinate exceeds `i64`.
    ///
    /// For DEF pin or via geometry referenced directly to a placement point,
    /// pass `(0, 0)` for both `macro_origin` and `macro_size`.
    pub fn transform_point(
        self,
        point: (i64, i64),
        placement: (i64, i64),
        macro_origin: (i64, i64),
        macro_size: (i64, i64),
    ) -> Option<(i64, i64)> {
        self.point_with_offset(
            point,
            self.placement_offset(placement, macro_origin, macro_size),
        )
    }

    /// Place an axis-aligned rectangle as `[llx, lly, urx, ury]`.
    /// The coordinate arguments follow [`Self::transform_point`].
    pub fn transform_rect(
        self,
        rect: [i64; 4],
        placement: (i64, i64),
        macro_origin: (i64, i64),
        macro_size: (i64, i64),
    ) -> Option<[i64; 4]> {
        self.place_bounds(
            rect.map(i128::from),
            self.placement_offset(placement, macro_origin, macro_size),
        )
    }

    pub(crate) fn macro_bounds(
        self,
        placement: (i64, i64),
        macro_origin: (i64, i64),
        macro_size: (i64, i64),
    ) -> Option<[i64; 4]> {
        let (ox, oy) = (i128::from(macro_origin.0), i128::from(macro_origin.1));
        let (width, height) = (i128::from(macro_size.0), i128::from(macro_size.1));
        self.place_bounds(
            [-ox, -oy, width - ox, height - oy],
            self.placement_offset(placement, macro_origin, macro_size),
        )
    }

    fn place_bounds(self, rect: [i128; 4], (x, y): (i128, i128)) -> Option<[i64; 4]> {
        let [llx, lly, urx, ury] = self.transform_wide_bounds(rect);
        let [Ok(llx), Ok(lly), Ok(urx), Ok(ury)] =
            [llx + x, lly + y, urx + x, ury + y].map(i64::try_from)
        else {
            return None;
        };
        Some([llx, lly, urx, ury])
    }

    /// Place a polygon, preserving the supplied vertex order. The coordinate
    /// arguments follow [`Self::transform_point`].
    pub fn transform_polygon(
        self,
        points: &[(i64, i64)],
        placement: (i64, i64),
        macro_origin: (i64, i64),
        macro_size: (i64, i64),
    ) -> Option<Vec<(i64, i64)>> {
        let offset = self.placement_offset(placement, macro_origin, macro_size);
        points
            .iter()
            .map(|&point| self.point_with_offset(point, offset))
            .collect()
    }

    pub(crate) fn transform_vector(self, x: i128, y: i128) -> (i128, i128) {
        match self {
            Self::N => (x, y),
            Self::S => (-x, -y),
            Self::E => (y, -x),
            Self::W => (-y, x),
            Self::FN => (-x, y),
            Self::FS => (x, -y),
            Self::FE => (-y, -x),
            Self::FW => (y, x),
        }
    }

    pub(crate) fn transform_bounds(self, rect: [i64; 4]) -> [i128; 4] {
        self.transform_wide_bounds(rect.map(i128::from))
    }

    fn transform_wide_bounds(self, [llx, lly, urx, ury]: [i128; 4]) -> [i128; 4] {
        let (x1, y1) = self.transform_vector(llx, lly);
        let (x2, y2) = self.transform_vector(urx, ury);
        [x1.min(x2), y1.min(y2), x1.max(x2), y1.max(y2)]
    }

    pub(crate) fn compose(self, child: Self) -> Self {
        let (x1, y1) = child.transform_vector(1, 0);
        let (x2, y2) = child.transform_vector(0, 1);
        let first = self.transform_vector(x1, y1);
        let second = self.transform_vector(x2, y2);
        Self::ALL
            .into_iter()
            .find(|&orient| {
                orient.transform_vector(1, 0) == first && orient.transform_vector(0, 1) == second
            })
            .expect("composing two LEF/DEF orientations produces a LEF/DEF orientation")
    }

    fn placement_offset(
        self,
        (x, y): (i64, i64),
        (ox, oy): (i64, i64),
        (width, height): (i64, i64),
    ) -> (i128, i128) {
        let [llx, lly, _, _] = self.transform_bounds([0, 0, width, height]);
        let (ox, oy) = self.transform_vector(i128::from(ox), i128::from(oy));
        (i128::from(x) + ox - llx, i128::from(y) + oy - lly)
    }

    fn point_with_offset(self, (x, y): (i64, i64), (dx, dy): (i128, i128)) -> Option<(i64, i64)> {
        let (x, y) = self.transform_vector(i128::from(x), i128::from(y));
        Some((i64::try_from(x + dx).ok()?, i64::try_from(y + dy).ok()?))
    }
}
